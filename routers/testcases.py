from fastapi import APIRouter, HTTPException, Depends, File, UploadFile, Form
from typing import List, Dict, Any, Optional
import pandas as pd
import io
import json

from .. import models
from .. import utils
from .. import database as db
from .. import config
from .users import get_current_any_user

router = APIRouter()

# -----------------------
# Helper utilities
# -----------------------
def _ensure_list_field(val) -> List[Any]:
    """
    Normalizes a DB column into a Python list.
    Accepts: None, list, JSON-string, comma-separated string.
    Returns: list (possibly empty)
    """
    if val is None:
        return []
    if isinstance(val, list):
        return val
    if isinstance(val, str):
        s = val.strip()
        if s == "":
            return []
        # try JSON
        try:
            parsed = json.loads(s)
            if isinstance(parsed, list):
                return parsed
        except Exception:
            pass
        # fallback: comma-separated
        if ',' in s:
            return [p.strip() for p in s.split(',') if p.strip()]
        # single value
        return [s] if s else []
    # unknown type -> wrap
    return [val]

# -----------------------
# Endpoints
# -----------------------

@router.post("/testcase/", response_model=models.TestCaseResponse,
          summary="Create a new testcase (requires login + project assignment)")
async def create_testcase(
    testcase: models.TestCaseCreate,
    current_user: dict = Depends(get_current_any_user)
):
    conn = None
    try:
        conn = await db.get_db_connection()
        userid = current_user["userid"]

        # --------------------------------------------------------------
        # 1. Verify the user is assigned to **any** of the requested projects
        # --------------------------------------------------------------
        user_proj_row = await conn.fetchrow(
            'SELECT projectid FROM projectuser WHERE userid = $1',
            userid
        )
        if not user_proj_row:
            raise HTTPException(status_code=403,
                                detail="You are not assigned to any project")

        # Normalize stored projectid into Python list
        allowed_projects = set(_ensure_list_field(user_proj_row.get("projectid")))
        requested_projects = set(testcase.projectid or [])
        if not (requested_projects & allowed_projects):
            raise HTTPException(
                status_code=403,
                detail="You are not assigned to any of the requested projects"
            )

        # --------------------------------------------------------------
        # 2. Generate next TCxxxx id
        # --------------------------------------------------------------
        next_tid = await utils.get_next_testcaseid(conn)

        # --------------------------------------------------------------
        # 3. INSERT – store tag and projectid as JSON strings
        # --------------------------------------------------------------
        await conn.execute(
            """
            INSERT INTO testcase
              (testcaseid, testdesc, pretestid, prereq, tag, projectid)
            VALUES ($1, $2, $3, $4, $5, $6)
            """,
            next_tid,
            testcase.testdesc,
            testcase.pretestid or None,   # NULL if empty
            testcase.prereq or None,
            json.dumps(testcase.tag or []),      # store as JSON string
            json.dumps(testcase.projectid or []) # store as JSON string
        )

        # --------------------------------------------------------------
        # 4. Return the created record (echo request lists)
        # --------------------------------------------------------------
        return models.TestCaseResponse(
            testcaseid=next_tid,
            testdesc=testcase.testdesc,
            pretestid=testcase.pretestid,
            prereq=testcase.prereq,
            tag=testcase.tag,
            projectid=testcase.projectid,
        )

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Database error: {e}")
    finally:
        if conn:
            await conn.close()


@router.post("/upload-testcases/", response_model=models.BulkUploadResponse)
async def upload_testcases_excel(
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_any_user)
):
    if not file.filename.endswith('.xlsx'):
        raise HTTPException(status_code=400, detail="Only .xlsx files are allowed")

    # Read Excel
    content = await file.read()
    df = pd.read_excel(io.BytesIO(content))

    # Required columns
    required = [
        "Test Case ID", "Test Case Description", "Prerequisite Test ID",
        "Prerequisite", "Tags", "Step", "Argument", "Project ID"
    ]
    missing = [c for c in required if c not in df.columns]
    if missing:
        raise HTTPException(status_code=400, detail=f"Missing columns: {', '.join(missing)}")

    # Clean data
    df = df.replace({pd.NA: None, float('nan'): None})
    df["Test Case ID"] = df["Test Case ID"].astype(str).str.strip()
    df["Test Case ID"] = df["Test Case ID"].replace({"nan": None})

    conn = None
    try:
        conn = await db.get_db_connection()
        userid = current_user["userid"]

        # Get allowed projects (normalize)
        user_proj = await conn.fetchrow(
            "SELECT projectid FROM projectuser WHERE userid = $1", userid
        )
        if not user_proj:
            raise HTTPException(status_code=403, detail="Not assigned to any project")
        allowed_projects = set(_ensure_list_field(user_proj.get("projectid")))

        created = 0
        total_steps = 0

        # State tracking
        current_tc_id: Optional[str] = None
        tc_data: Dict[str, Any] = {}
        steps: List[str] = []
        args: List[str] = []

        for idx, row in df.iterrows():
            raw_tc_id = row["Test Case ID"]
            tc_id = raw_tc_id if raw_tc_id and raw_tc_id not in ("", "nan", "None") else None

            # --- NEW TEST CASE STARTS ---
            if tc_id and tc_id != current_tc_id:
                # Save previous test case
                if current_tc_id:
                    # utils._save_testcase_and_steps needs to accept JSON for tag/projectid
                    await utils._save_testcase_and_steps(
                        conn=conn,
                        tc_id=current_tc_id,
                        data=tc_data,
                        steps=steps,
                        args=args,
                        allowed_projects=allowed_projects
                    )
                    created += 1
                    total_steps += len(steps)

                # Start new test case
                current_tc_id = tc_id
                tc_data = {
                    "desc": str(row["Test Case Description"] or "").strip(),
                    "pretestid": str(row["Prerequisite Test ID"] or "").strip() or None,
                    "prereq": str(row["Prerequisite"] or "").strip() or None,
                    "tags_raw": str(row["Tags"] or ""),
                    "proj_raw": str(row["Project ID"] or "")
                }
                steps = []
                args = []

            # --- ALWAYS collect step + argument ---
            step = str(row["Step"] or "").strip()
            arg = str(row["Argument"] or "").strip()
            if step:  # only add if step is not empty
                steps.append(step)
                args.append(arg)

        # --- SAVE FINAL TEST CASE ---
        if current_tc_id:
            await utils._save_testcase_and_steps(
                conn=conn,
                tc_id=current_tc_id,
                data=tc_data,
                steps=steps,
                args=args,
                allowed_projects=allowed_projects
            )
            created += 1
            total_steps += len(steps)

        return models.BulkUploadResponse(
            message="Upload successful",
            testcases_created=created,
            total_steps=total_steps
        )

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Upload failed: {str(e)}")
    finally:
        if conn:
            await conn.close()


@router.get("/projects/{project_id}/testcases", response_model=List[models.TestCaseInfo],
         summary="Get all test cases in a specific project (user must be assigned)")
async def get_testcases_in_project(
    project_id: str,
    current_user: dict = Depends(get_current_any_user)
):
    conn = None
    try:
        conn = await db.get_db_connection()
        userid = current_user["userid"]

        # 1. Verify user has access to this project by reading and checking membership in Python
        pu = await conn.fetchrow("SELECT projectid FROM projectuser WHERE userid = $1", userid)
        if not pu:
            raise HTTPException(status_code=403, detail="You are not assigned to this project")
        if project_id not in _ensure_list_field(pu.get("projectid")):
            raise HTTPException(status_code=403, detail="You are not assigned to this project")

        # 2. Fetch testcases that contain this project in their JSON projectid field.
        # Use json_each if available; otherwise fallback to retrieving all and filtering in Python.
        try:
            testcases = await conn.fetch(
                """
                SELECT testcaseid, testdesc, pretestid, prereq, tag, projectid
                FROM testcase
                WHERE EXISTS (
                    SELECT 1 FROM json_each(testcase.projectid) WHERE value = $1
                )
                ORDER BY testcaseid
                """,
                project_id
            )
            # parse fields and return
            result = []
            for tc in testcases:
                result.append(models.TestCaseInfo(
                    testcaseid=tc["testcaseid"],
                    testdesc=tc["testdesc"],
                    pretestid=tc["pretestid"],
                    prereq=tc["prereq"],
                    tag=_ensure_list_field(tc.get("tag")),
                    projectid=_ensure_list_field(tc.get("projectid"))
                ))
            return result
        except Exception:
            # Fallback: fetch all and filter in Python (safe)
            all_tcs = await conn.fetch(
                "SELECT testcaseid, testdesc, pretestid, prereq, tag, projectid FROM testcase ORDER BY testcaseid"
            )
            result = []
            for tc in all_tcs:
                proj_list = _ensure_list_field(tc.get("projectid"))
                if project_id in proj_list:
                    result.append(models.TestCaseInfo(
                        testcaseid=tc["testcaseid"],
                        testdesc=tc["testdesc"],
                        pretestid=tc["pretestid"],
                        prereq=tc["prereq"],
                        tag=_ensure_list_field(tc.get("tag")),
                        projectid=proj_list
                    ))
            return result

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error fetching test cases: {str(e)}")
    finally:
        if conn:
            await conn.close()


@router.get("/testcases/{testcase_id}/steps", response_model=models.TestStepInfo,
         summary="Get steps and arguments for a specific test case (user must have project access)")
async def get_testcase_steps(
    testcase_id: str,
    current_user: dict = Depends(get_current_any_user)
):
    conn = None
    try:
        conn = await db.get_db_connection()
        userid = current_user["userid"]

        # 1. Get test case + its project(s)
        tc = await conn.fetchrow(
            "SELECT projectid FROM testcase WHERE testcaseid = $1",
            testcase_id
        )
        if not tc:
            raise HTTPException(status_code=404, detail="Test case not found")

        # 2. Check if user has access to ANY of the projects — perform Python overlap check
        pu = await conn.fetchrow("SELECT projectid FROM projectuser WHERE userid = $1", userid)
        if not pu:
            raise HTTPException(status_code=403, detail="You don't have access to this test case")
        user_projects = set(_ensure_list_field(pu.get("projectid")))
        tc_projects = set(_ensure_list_field(tc.get("projectid")))
        if not (user_projects & tc_projects):
            raise HTTPException(status_code=403, detail="You don't have access to this test case")

        # 3. Fetch steps
        steps_row = await conn.fetchrow(
            "SELECT steps, args, stepnum FROM teststep WHERE testcaseid = $1",
            testcase_id
        )
        if not steps_row:
            raise HTTPException(status_code=404, detail="Steps not found for this test case")

        return models.TestStepInfo(
            testcaseid=testcase_id,
            steps=_ensure_list_field(steps_row.get("steps")),
            args=_ensure_list_field(steps_row.get("args")),
            stepnum=steps_row.get("stepnum") or 0
        )

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error fetching steps: {str(e)}")
    finally:
        if conn:
            await conn.close()


@router.post("/testscripts/upload", response_model=models.TestScriptResponse,
          summary="Upload a Python script for a test case (requires authorization)")
async def upload_test_script(
    testcaseid: str = Form(...),  # Get testcaseid from form data
    scriptfile: UploadFile = File(..., description="Python script (.py) file"),
    current_user: dict = Depends(get_current_any_user)
):
    conn = None
    try:
        conn = await db.get_db_connection()
        userid = current_user["userid"]

        # 1. Validate file type
        if not scriptfile.filename.endswith('.py'):
            raise HTTPException(status_code=400, detail="Only .py files are allowed")

        # 2. Read script content
        script_content = await scriptfile.read()
        script_text = script_content.decode('utf-8')  # Preserve indentation

        # 3. Fetch projectid from testcase
        tc_project = await conn.fetchrow(
            "SELECT projectid FROM testcase WHERE testcaseid = $1",
            testcaseid
        )
        if not tc_project:
            raise HTTPException(status_code=404, detail="Test case not found")
        project_ids = _ensure_list_field(tc_project.get("projectid"))  # Array of project IDs
        if not project_ids:
            raise HTTPException(status_code=400, detail="No project associated with this test case")

        # 4. Verify user has access to any of the projects
        pu = await conn.fetchrow("SELECT projectid FROM projectuser WHERE userid = $1", userid)
        if not pu:
            raise HTTPException(status_code=403, detail="You are not authorized for this test case's project")
        user_projects = set(_ensure_list_field(pu.get("projectid")))
        if not (user_projects & set(project_ids)):
            raise HTTPException(status_code=403, detail="You are not authorized for this test case's project")

        # 5. Insert script into testscript table
        # Use INSERT OR REPLACE to upsert the script in SQLite
        project_id = project_ids[0]  # assume primary project
        await conn.execute(
            """
            INSERT OR REPLACE INTO testscript (testcaseid, projectid, script)
            VALUES ($1, $2, $3)
            """,
            testcaseid, project_id, script_text
        )

        return models.TestScriptResponse(
            testcaseid=testcaseid,
            projectid=project_id,
            message="Script uploaded successfully"
        )

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Script upload failed: {str(e)}")
    finally:
        if conn:
            await conn.close()
