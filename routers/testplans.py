from fastapi import APIRouter, HTTPException, Depends
from fastapi.responses import StreamingResponse
import json
import logging
from typing import List, Dict, Optional
from .. import models
from .. import utils
from .. import database as db
from .. import config
from .users import get_current_any_user

# Configure logging
logging.basicConfig(level=logging.DEBUG)
logger = logging.getLogger(__name__)

router = APIRouter()

# Helper to normalize stored list-like fields (JSON, CSV, list, etc.)
def _ensure_list_field(val) -> List[str]:
    if val is None:
        return []
    if isinstance(val, list):
        return [str(x) for x in val]
    if isinstance(val, str):
        s = val.strip()
        if s == "":
            return []
        try:
            parsed = json.loads(s)
            if isinstance(parsed, list):
                return [str(x) for x in parsed]
        except Exception:
            pass
        if ',' in s:
            return [p.strip() for p in s.split(',') if p.strip()]
        return [s]
    return [str(val)]

@router.get("/testplan/{testcase_id}")
async def get_testplan_json(testcase_id: str, current_user: dict = Depends(get_current_any_user)):
    conn = None
    try:
        conn = await db.get_db_connection()
        userid = current_user["userid"]

        # 1. Verify access: get testcase's projectids
        tc_project = await conn.fetchrow("SELECT projectid FROM testcase WHERE testcaseid = $1", testcase_id)
        if not tc_project:
            raise HTTPException(status_code=404, detail="Test case not found")
        tc_projects = set(_ensure_list_field(tc_project.get("projectid")))

        # get user's projects and check overlap in Python
        pu = await conn.fetchrow("SELECT projectid FROM projectuser WHERE userid = $1", userid)
        if not pu:
            raise HTTPException(status_code=403, detail="Unauthorized")
        user_projects = set(_ensure_list_field(pu.get("projectid")))
        if not (user_projects & tc_projects):
            raise HTTPException(status_code=403, detail="Unauthorized")

        # 2. Get prerequisite chain (utils function expected to work with wrapper)
        prereq_chain = await utils.get_prereq_chain(conn, testcase_id)
        logger.debug(f"Prerequisite chain: {prereq_chain}")

        # 3. Build categorized result
        result = {
            "pretestid - steps": {},
            "pretestid - scripts": {},
            "current testid": testcase_id,
            "current - bdd steps": {}
        }

        # Process prerequisites (all except the last which is current)
        for tc_id in (prereq_chain[:-1] if len(prereq_chain) > 1 else []):
            # read steps/args from teststep
            steps_row = await conn.fetchrow("SELECT steps, args FROM teststep WHERE testcaseid = $1", tc_id)
            if steps_row and steps_row.get("steps"):
                steps_list = _ensure_list_field(steps_row.get("steps"))
                args_list = _ensure_list_field(steps_row.get("args"))
                # zip into dict; if lengths mismatch, pair up to min length
                length = min(len(steps_list), len(args_list))
                result["pretestid - steps"][tc_id] = dict(zip(steps_list[:length], args_list[:length]))

            # read script (may be JSON or raw)
            script_row = await conn.fetchrow("SELECT script FROM testscript WHERE testcaseid = $1", tc_id)
            if script_row and script_row.get("script"):
                script_val = script_row.get("script")
                # if JSON string, keep parsed JSON, else raw text
                try:
                    parsed = json.loads(script_val) if isinstance(script_val, str) else script_val
                    result["pretestid - scripts"][tc_id] = parsed
                except Exception:
                    result["pretestid - scripts"][tc_id] = script_val

        # Current test case steps
        current_steps = await conn.fetchrow("SELECT steps, args FROM teststep WHERE testcaseid = $1", testcase_id)
        if current_steps and current_steps.get("steps"):
            steps_list = _ensure_list_field(current_steps.get("steps"))
            args_list = _ensure_list_field(current_steps.get("args"))
            length = min(len(steps_list), len(args_list))
            result["current - bdd steps"] = dict(zip(steps_list[:length], args_list[:length]))

        # 4. Return JSON with download header
        json_str = json.dumps(result, indent=2, ensure_ascii=False)
        return StreamingResponse(
            iter([json_str.encode("utf-8")]),
            media_type="application/json",
            headers={"Content-Disposition": f"attachment; filename=testplan_{testcase_id}.json"}
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Test plan error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed: {str(e)}")
    finally:
        if conn:
            await conn.close()
