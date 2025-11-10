import string
from datetime import datetime, date
from jose import JWTError, jwt
from fastapi import HTTPException
import logging
from concurrent.futures import ThreadPoolExecutor
import asyncio
import os
import tempfile
import subprocess
import sys
import io
import json
import traceback
from selenium import webdriver
from .config import SECRET_KEY, ALGORITHM
from .database import get_db_connection
from typing import Optional, List

# Set up logging
logging.basicConfig(level=logging.DEBUG, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)


def _ensure_list_field(val) -> List[str]:
    """
    Normalize DB field into a Python list of strings.
    Accepts: None, list, JSON-string, comma-separated string.
    """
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


# Function to generate prefix from role
def get_prefix_from_role(role: str) -> Optional[str]:
    if not role.startswith("role-"):
        return None
    try:
        role_num = int(role.split("-")[1])
        if role_num < 1 or role_num > 26:  # Limit to a-z
            return None
        return string.ascii_lowercase[role_num - 1]
    except (ValueError, IndexError):
        return None


# Function to generate next sequential projectid (PJ0001, PJ0002, etc.)
async def get_next_projectid(conn):
    """
    Uses SELECT MAX(projectid) and returns next PJxxxx.
    Works with wrapper that returns dict rows.
    """
    row = await conn.fetchrow('SELECT MAX(projectid) AS mx FROM project')
    max_pid = row.get('mx') if row else None
    if max_pid is None:
        return "PJ0001"
    try:
        num = int(max_pid[2:]) + 1  # Assumes format 'PJxxxx'
        return f"PJ{num:04d}"
    except (ValueError, IndexError):
        raise HTTPException(status_code=500, detail="Invalid projectid format in database. Expected 'PJxxxx'.")


# Function to generate next sequential testcaseid (TC0001, TC0002, etc.)
async def get_next_testcaseid(conn):
    row = await conn.fetchrow('SELECT MAX(testcaseid) AS mx FROM testcase')
    max_tid = row.get('mx') if row else None
    if max_tid is None:
        return "TC0001"
    try:
        num = int(max_tid[2:]) + 1  # Assumes format 'TCxxxx'
        return f"TC{num:04d}"
    except (ValueError, IndexError):
        raise HTTPException(status_code=500, detail="Invalid testcaseid format in database. Expected 'TCxxxx'.")


async def get_next_exeid(conn):
    """Generate the next sequential exeid (EX0001, EX0002, etc.) with robust handling."""
    row = await conn.fetchrow('SELECT MAX(exeid) AS mx FROM execution')
    max_eid = row.get('mx') if row else None
    if max_eid is None:
        return "EX0001"
    try:
        if not isinstance(max_eid, str) or not max_eid.startswith("EX") or len(max_eid) != 6 or not max_eid[2:].isdigit():
            raise ValueError(f"Invalid exeid format: {max_eid}. Expected 'EX' followed by 4 digits.")
        num = int(max_eid[2:]) + 1
        if num > 9999:
            raise ValueError("Exceeded maximum exeid limit (EX9999).")
        return f"EX{num:04d}"
    except ValueError as e:
        raise HTTPException(status_code=500, detail=f"Invalid exeid format in database: {str(e)}. Please correct existing data or clear the execution table.")


# Token validation: returns dict with userid and role (if present)
async def validate_token(token: str):
    try:
        logger.debug(f"Validating token: {token}")
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        userid = payload.get("userid")
        role = payload.get("role")
        if not userid:
            logger.error(f"Token payload invalid: {payload}")
            return None
        logger.debug(f"Token validated, userid: {userid}, role: {role}")
        return {"userid": userid, "role": role}
    except JWTError as e:
        logger.error(f"Token decoding failed: {str(e)} with token: {token}")
        return None


def indent_block(text, prefix, skip_first_line=False):
    """Indent each line in text with the given prefix, optionally skipping the first line."""
    if '\n' not in text:
        parts = text.split(';')
        text = '\n'.join(part.strip() + ';' for part in parts if part.strip())
        text = text.replace('with ', 'with\n    ').replace('\n\n', '\n')
    lines = text.split('\n')
    if not lines:
        return text
    result = []
    indent_next = skip_first_line
    for i, line in enumerate(lines):
        stripped_line = line.lstrip()
        if not stripped_line:
            continue
        if skip_first_line and i == 0:
            result.append(line)
            if 'with' in stripped_line:
                indent_next = True
        elif indent_next:
            result.append(prefix + stripped_line)
            if not stripped_line.startswith('with'):
                indent_next = False
        else:
            result.append(prefix + stripped_line)
    return '\n'.join(result)


# ------------------------------------------------------------------
# HELPER: Save one test case + steps (SQLite-compatible)
# ------------------------------------------------------------------
async def _save_testcase_and_steps(
    conn,
    tc_id: str,
    data: dict,
    steps: list,
    args: list,
    allowed_projects: set
):
    """
    Saves a test case and its steps into SQLite-compatible schema.
    - Stores tag, projectid, steps, args as JSON strings.
    - Validates project access using allowed_projects (set of strings).
    """
    # --- 1. Resolve Test Case ID ---
    if not tc_id or tc_id in ("", "nan", "None"):
        tc_id = await get_next_testcaseid(conn)
    else:
        exists = await conn.fetchrow("SELECT 1 AS present FROM testcase WHERE testcaseid = $1", tc_id)
        if exists and exists.get("present"):
            raise HTTPException(status_code=400, detail=f"Test Case ID '{tc_id}' already exists")

    # --- 2. Parse tags & projects (accept CSV or JSON) ---
    tags = [t.strip() for t in str(data.get("tags_raw", "")).replace(';', ',').split(',') if t.strip()]
    projectids = [p.strip() for p in str(data.get("proj_raw", "")).replace(';', ',').split(',') if p.strip()]

    # --- 3. Validate project access ---
    if not projectids:
        raise HTTPException(status_code=400, detail="Project ID is required")
    if not (set(projectids) <= set(allowed_projects)):
        raise HTTPException(
            status_code=403,
            detail=f"Access denied to project(s): {set(projectids) - set(allowed_projects)}"
        )

    # --- 4. Validate step/arg count ---
    if len(steps) != len(args):
        raise HTTPException(
            status_code=400,
            detail=f"Step count ({len(steps)}) ≠ Argument count ({len(args)}) for {tc_id}"
        )
    if len(steps) == 0:
        raise HTTPException(status_code=400, detail=f"No steps defined for {tc_id}")

    # --- 5. Insert testcase (store lists as JSON strings) ---
    try:
        await conn.execute(
            """
            INSERT INTO testcase (testcaseid, testdesc, pretestid, prereq, tag, projectid)
            VALUES ($1, $2, $3, $4, $5, $6)
            """,
            tc_id,
            data.get("desc"),
            data.get("pretestid"),
            data.get("prereq"),
            json.dumps(tags),
            json.dumps(projectids)
        )
    except Exception as e:
        # If insertion fails, surface the error (unique constraint etc.)
        logger.error(f"Failed to insert testcase {tc_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to insert testcase: {str(e)}")

    # --- 6. Insert teststep (store steps/args as JSON). Use INSERT OR REPLACE for SQLite upsert.
    try:
        await conn.execute(
            """
            INSERT OR REPLACE INTO teststep (testcaseid, steps, args, stepnum)
            VALUES ($1, $2, $3, $4)
            """,
            tc_id,
            json.dumps(steps),
            json.dumps(args),
            len(steps)
        )
    except Exception as e:
        logger.error(f"Failed to insert teststep for {tc_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to insert test steps: {str(e)}")


# Helper function to get prerequisite chain
async def get_prereq_chain(conn, testcase_id: str, visited: set = None):
    """Recursively get all prerequisite test cases in order."""
    if visited is None:
        visited = set()
    if testcase_id in visited:
        return []

    visited.add(testcase_id)
    chain = []

    # Fetch pretestid
    pretest_row = await conn.fetchrow(
        "SELECT pretestid FROM testcase WHERE testcaseid = $1",
        testcase_id
    )
    pretestid = pretest_row.get("pretestid") if pretest_row else None

    if pretestid:
        prereq_chain = await get_prereq_chain(conn, pretestid, visited)
        chain.extend(prereq_chain)

    chain.append(testcase_id)
    return chain
