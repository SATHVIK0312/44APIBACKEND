from fastapi import APIRouter, HTTPException, Depends, Body, File, UploadFile
import pandas as pd
import io
from typing import List, Optional
from .. import models
from .. import utils
from .. import database as db
from .. import config
import json

from .users import get_current_user, get_current_any_user

router = APIRouter()

# -----------------------
# Helper utilities
# -----------------------
def _ensure_list_field(val) -> List[str]:
    """
    Normalizes a DB column into a Python list of strings.
    Accepts: None, list, JSON-string, comma-separated string.
    Returns: list (possibly empty)
    """
    if val is None:
        return []
    if isinstance(val, list):
        # coerce to strings
        return [str(x) for x in val]
    if isinstance(val, str):
        s = val.strip()
        if s == "":
            return []
        # try JSON first
        try:
            parsed = json.loads(s)
            if isinstance(parsed, list):
                return [str(x) for x in parsed]
        except Exception:
            pass
        # fallback: comma-separated
        if ',' in s:
            return [p.strip() for p in s.split(',') if p.strip()]
        # single value
        return [s] if s else []
    # unknown type -> wrap
    return [str(val)]

# -----------------------
# Endpoints
# -----------------------

@router.post("/project/", response_model=models.ProjectResponse, summary="Create a new project")
async def create_project(project: models.ProjectCreate):
    conn = None
    try:
        conn = await db.get_db_connection()

        # Generate next sequential and unique projectid
        next_projectid = await utils.get_next_projectid(conn)

        # Double-check uniqueness (handles potential race conditions or invalid data)
        existing_project = await conn.fetchrow(
            'SELECT projectid FROM project WHERE projectid = $1', next_projectid
        )
        if existing_project:
            raise HTTPException(status_code=500, detail="Failed to generate unique projectid. Please try again.")

        # Insert the project
        await conn.execute(
            '''
            INSERT INTO project (projectid, title, startdate, projecttype, description)
            VALUES ($1, $2, $3, $4, $5)
            ''',
            next_projectid, project.title, project.startdate, project.projecttype, project.description
        )

        return models.ProjectResponse(
            projectid=next_projectid,
            title=project.title,
            startdate=project.startdate,
            projecttype=project.projecttype,
            description=project.description
        )

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Database error: {str(e)}")

    finally:
        if conn:
            await conn.close()


@router.post("/projectuser/", response_model=models.BulkAssignmentResponse,
          summary="Assign project access to users (single or bulk via Excel)")
async def assign_project_access(
        current_user: dict = Depends(get_current_user),
        assignment: Optional[models.AssignmentCreate] = Body(None),
        file: Optional[UploadFile] = File(None)
):
    if not assignment and not file:
        raise HTTPException(status_code=400, detail="Either provide JSON body or upload an Excel file.")

    conn = None
    try:
        conn = await db.get_db_connection()
        assigned = []

        if file:
            # Handle Excel upload
            if not file.filename.endswith('.xlsx'):
                raise HTTPException(status_code=400, detail="Only .xlsx files are supported.")

            # Read Excel into DataFrame
            content = await file.read()
            df = pd.read_excel(io.BytesIO(content))

            # Validate columns
            required_cols = ['userid', 'projectid']
            if not all(col in df.columns for col in required_cols):
                raise HTTPException(status_code=400, detail=f"Excel must have columns: {', '.join(required_cols)}")

            # Group by userid and collect unique projectids
            grouped = df.groupby('userid')['projectid'].apply(lambda x: list(set(x.dropna().astype(str)))).to_dict()

            for target_userid, projectids in grouped.items():
                if not projectids:
                    continue

                # Assign (append if exists). Use fetchrow to read existing value.
                existing_row = await conn.fetchrow('SELECT projectid FROM projectuser WHERE userid = $1', target_userid)
                if existing_row and existing_row.get("projectid"):
                    existing_pids = _ensure_list_field(existing_row.get("projectid"))
                    all_pids = list(dict.fromkeys(existing_pids + [str(p) for p in projectids]))  # preserve order, dedupe
                    await conn.execute('UPDATE projectuser SET projectid = $1 WHERE userid = $2', json.dumps(all_pids), target_userid)
                else:
                    # Insert, store project list as JSON
                    await conn.execute('INSERT INTO projectuser (userid, projectid) VALUES ($1, $2)', target_userid, json.dumps([str(p) for p in projectids]))

                assigned.append(models.AssignmentResponse(userid=target_userid, projectids=projectids))

        else:
            # Handle single JSON assignment
            target_userid = assignment.userid
            projectids = [str(x) for x in (assignment.projectids or [])]

            if not projectids:
                raise HTTPException(status_code=400, detail="projectids list cannot be empty.")

            # Assign (append if exists)
            existing_row = await conn.fetchrow('SELECT projectid FROM projectuser WHERE userid = $1', target_userid)
            if existing_row and existing_row.get("projectid"):
                existing_pids = _ensure_list_field(existing_row.get("projectid"))
                all_pids = list(dict.fromkeys(existing_pids + projectids))
                await conn.execute('UPDATE projectuser SET projectid = $1 WHERE userid = $2', json.dumps(all_pids), target_userid)
            else:
                await conn.execute('INSERT INTO projectuser (userid, projectid) VALUES ($1, $2)', target_userid, json.dumps(projectids))

            assigned.append(models.AssignmentResponse(userid=target_userid, projectids=projectids))

        return models.BulkAssignmentResponse(
            message="Access assigned successfully.",
            assigned=assigned
        )

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Database error: {str(e)}")

    finally:
        if conn:
            await conn.close()


@router.get("/my-projects", response_model=List[models.ProjectInfo],
         summary="Get all projects assigned to the current user")
async def get_my_projects(current_user: dict = Depends(get_current_any_user)):
    conn = None
    try:
        conn = await db.get_db_connection()
        userid = current_user["userid"]

        # Get user's project IDs (normalize)
        proj_row = await conn.fetchrow(
            "SELECT projectid FROM projectuser WHERE userid = $1", userid
        )
        if not proj_row or not proj_row.get("projectid"):
            return []

        user_project_ids = _ensure_list_field(proj_row.get("projectid"))

        # Fetch full project details
        projects = []
        for pid in user_project_ids:
            project = await conn.fetchrow(
                """
                SELECT projectid, title, startdate, projecttype, description
                FROM project WHERE projectid = $1
                """,
                pid
            )
            if project:
                projects.append(models.ProjectInfo(
                    projectid=project["projectid"],
                    title=project["title"],
                    startdate=project["startdate"],
                    projecttype=project["projecttype"],
                    description=project["description"]
                ))

        return projects

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error fetching projects: {str(e)}")
    finally:
        if conn:
            await conn.close()
