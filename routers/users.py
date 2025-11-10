from fastapi import APIRouter, HTTPException, Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt
from typing import List, Dict, Optional
import json

from .. import models
from .. import utils
from .. import database as db
from .. import config

security = HTTPBearer()
router = APIRouter()

# Helper to normalize list-like DB fields (JSON string, CSV, Python list)
def _ensure_list_field(val) -> List[str]:
    if val is None:
        return []
    if isinstance(val, list):
        return [str(x) for x in val]
    if isinstance(val, str):
        s = val.strip()
        if s == "":
            return []
        # try parse JSON array
        try:
            parsed = json.loads(s)
            if isinstance(parsed, list):
                return [str(x) for x in parsed]
        except Exception:
            pass
        # fallback CSV
        if ',' in s:
            return [p.strip() for p in s.split(',') if p.strip()]
        return [s]
    # fallback: coerce to string
    return [str(val)]

# JWT dependency to get current user and check role (for role-1 only)
async def get_current_user(credentials: HTTPAuthorizationCredentials = Depends(security)):
    try:
        payload = jwt.decode(credentials.credentials, config.SECRET_KEY, algorithms=[config.ALGORITHM])
        userid: str = payload.get("userid")
        role: str = payload.get("role")
        if userid is None or role != "role-1":
            raise HTTPException(status_code=403, detail="You are not Authorised")
        return {"userid": userid, "role": role}
    except (JWTError, ValueError):
        raise HTTPException(status_code=401, detail="Invalid authentication token")

# JWT dependency to get current user for any role
async def get_current_any_user(credentials: HTTPAuthorizationCredentials = Depends(security)):
    try:
        payload = jwt.decode(credentials.credentials, config.SECRET_KEY, algorithms=[config.ALGORITHM])
        userid: str = payload.get("userid")
        role: str = payload.get("role")
        if userid is None:
            raise HTTPException(status_code=401, detail="Invalid authentication token")
        return {"userid": userid, "role": role}
    except (JWTError, ValueError):
        raise HTTPException(status_code=401, detail="Invalid authentication token")


@router.post("/user/", response_model=models.UserResponse, summary="Create a new user")
async def create_user(user: models.UserCreate):
    # Validate role
    prefix = utils.get_prefix_from_role(user.role)
    if prefix is None:
        raise HTTPException(status_code=400,
                            detail="Invalid role. Must be 'role-1', 'role-2', etc. (up to role-26 for a-z).")

    conn = None
    try:
        conn = await db.get_db_connection()

        # Check if email already exists (assuming mail should be unique)
        existing_user = await conn.fetchrow(
            'SELECT userid FROM "user" WHERE mail = $1', user.mail
        )
        if existing_user:
            raise HTTPException(status_code=400, detail="Email already exists.")

        # Count existing users with that prefix and role; compute next id
        # Build LIKE pattern in Python to avoid db-specific concatenation issues
        like_pattern = f"{prefix}%"
        count_row = await conn.fetchrow(
            'SELECT COUNT(*) AS cnt FROM "user" WHERE userid LIKE $1 AND role = $2', like_pattern, user.role
        )
        current_count = int(count_row.get("cnt", 0)) if count_row else 0
        next_num = current_count + 1
        new_userid = f"{prefix}{next_num}"

        # Check if this userid already exists (in case of edge cases)
        existing_userid = await conn.fetchrow(
            'SELECT userid FROM "user" WHERE userid = $1', new_userid
        )
        if existing_userid:
            raise HTTPException(status_code=500, detail="Failed to generate unique userid. Please try again.")

        # Insert the user
        await conn.execute(
            '''
            INSERT INTO "user" (name, mail, password, userid, role)
            VALUES ($1, $2, $3, $4, $5)
            ''',
            user.name, user.mail, user.password, new_userid, user.role
        )

        return models.UserResponse(
            name=user.name,
            mail=user.mail,
            userid=new_userid,
            role=user.role
        )

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Database error: {str(e)}")

    finally:
        if conn:
            await conn.close()


@router.post("/login/", response_model=models.LoginResponse, summary="Login and retrieve user projects")
async def login_user(login: models.LoginCreate):
    conn = None
    try:
        conn = await db.get_db_connection()

        # Check credentials by name (username) and password
        user_record = await conn.fetchrow(
            'SELECT userid, role FROM "user" WHERE name = $1 AND password = $2',
            login.username, login.password
        )

        if not user_record:
            raise HTTPException(status_code=401, detail="Invalid username or password")

        userid = user_record['userid']
        role = user_record['role']

        # Generate JWT token
        token = jwt.encode({"userid": userid, "role": role}, config.SECRET_KEY, algorithm=config.ALGORITHM)

        # Get projectids from projectuser table (stored as JSON/string)
        projectids_record = await conn.fetchrow(
            'SELECT projectid FROM projectuser WHERE userid = $1',
            userid
        )

        projects = []
        if projectids_record and projectids_record.get('projectid'):
            projectids = _ensure_list_field(projectids_record.get('projectid'))

            # Fetch details for each projectid from project table
            for pid in projectids:
                project_record = await conn.fetchrow(
                    'SELECT projectid, title, startdate, projecttype, description FROM project WHERE projectid = $1',
                    pid
                )
                if project_record:
                    projects.append(models.ProjectResponse(
                        projectid=project_record['projectid'],
                        title=project_record['title'],
                        startdate=project_record['startdate'],
                        projecttype=project_record['projecttype'],
                        description=project_record['description']
                    ))

        return models.LoginResponse(
            userid=userid,
            role=role,
            token=token,
            projects=projects
        )

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Database error: {str(e)}")

    finally:
        if conn:
            await conn.close()


@router.get("/me", response_model=models.UserDashboardResponse, summary="Get current user's projects, test cases, and steps")
async def get_user_dashboard(current_user: dict = Depends(get_current_any_user)):
    conn = None
    try:
        conn = await db.get_db_connection()
        userid = current_user["userid"]

        # 1. Get user's assigned projects
        proj_row = await conn.fetchrow(
            "SELECT projectid FROM projectuser WHERE userid = $1", userid
        )
        if not proj_row or not proj_row.get("projectid"):
            return models.UserDashboardResponse(
                userid=userid,
                role=current_user.get("role"),
                projects=[]
            )

        user_project_ids = _ensure_list_field(proj_row.get("projectid"))

        # 2. Fetch project details and associated testcases/steps
        projects = []
        for pid in user_project_ids:
            project = await conn.fetchrow(
                """
                SELECT projectid, title, startdate, projecttype, description
                FROM project WHERE projectid = $1
                """,
                pid
            )
            if not project:
                continue

            # 3. Get test cases for this project
            # Since projectid is stored as JSON list in testcase.projectid, fetch all testcases for project and filter
            all_testcases = await conn.fetch(
                """
                SELECT testcaseid, testdesc, pretestid, prereq, tag, projectid
                FROM testcase
                """
            )

            testcases = []
            for tc in all_testcases:
                tc_project_list = _ensure_list_field(tc.get("projectid"))
                if str(pid) not in [str(x) for x in tc_project_list]:
                    continue

                # 4. Get steps for this test case
                steps_row = await conn.fetchrow(
                    "SELECT steps, args, stepnum FROM teststep WHERE testcaseid = $1",
                    tc["testcaseid"]
                )

                steps_data = models.StepResponse(
                    steps=_ensure_list_field(steps_row.get("steps")) if steps_row else [],
                    args=_ensure_list_field(steps_row.get("args")) if steps_row else [],
                    stepnum=steps_row.get("stepnum") if steps_row else 0
                ) if steps_row else models.StepResponse(steps=[], args=[], stepnum=0)

                testcases.append(models.TestCaseWithSteps(
                    testcaseid=tc["testcaseid"],
                    testdesc=tc["testdesc"],
                    pretestid=tc["pretestid"],
                    prereq=tc["prereq"],
                    tag=_ensure_list_field(tc.get("tag")),
                    projectid=_ensure_list_field(tc.get("projectid")),
                    steps=steps_data
                ))

            projects.append(models.ProjectWithTestCases(
                projectid=project["projectid"],
                title=project["title"],
                startdate=project["startdate"],
                projecttype=project["projecttype"],
                description=project["description"],
                testcases=testcases
            ))

        return models.UserDashboardResponse(
            userid=userid,
            role=current_user.get("role"),
            projects=projects
        )

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Dashboard error: {str(e)}")
    finally:
        if conn:
            await conn.close()
