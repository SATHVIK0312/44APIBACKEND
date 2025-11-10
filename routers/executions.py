from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect, UploadFile, Depends
from typing import List, Dict, Optional
import json
from fastapi.responses import StreamingResponse
import subprocess
import logging
import os
import tempfile
from datetime import datetime
from .. import models
from .. import utils
from .. import database as db
from .. import config
from .users import get_current_any_user
from concurrent.futures import ThreadPoolExecutor
import asyncio
import sys
import io
import traceback
# selenium import left in user code; keep it but beware of environment
from selenium import webdriver

router = APIRouter()

# -----------------------
# Helpers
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
        return [str(x) for x in val]
    if isinstance(val, str):
        s = val.strip()
        if s == "":
            return []
        # try JSON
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
    return [str(val)]

def _placeholders_for_in(seq):
    """
    Return (placeholders, flat_list) for SQL IN clause placeholders and values.
    Example: seq = [a,b] -> ("?,?", [a,b])
    Note: Our DB wrapper translates $1 placeholders; we will use explicit ? only when building raw sqlite IN queries.
    """
    if not seq:
        return "", []
    placeholders = ",".join("?" for _ in seq)
    return placeholders, list(seq)

# -----------------------
# WebSocket execute endpoint
# -----------------------
@router.websocket("/testcases/{testcase_id}/execute-ws")
async def execute_testcase(
    websocket: WebSocket,
    testcase_id: str,
    script_type: str
):
    await websocket.accept()
    utils.logger.debug(f"WebSocket accepted for testcase_id: {testcase_id}, script_type: {script_type}")

    # Extract token from headers
    token = None
    if "headers" in websocket.scope:
        headers = dict(websocket.scope["headers"])
        auth_header = headers.get(b"authorization")
        if auth_header and isinstance(auth_header, bytes) and auth_header.startswith(b"Bearer "):
            token = auth_header.decode().split("Bearer ")[1].strip()
    if not token:
        error_msg = {"error": "Authorization token missing"}
        utils.logger.error(f"Validation failed: {error_msg}")
        await websocket.send_text(json.dumps(error_msg))
        await websocket.close()
        return

    # Validate token
    current_user = await utils.validate_token(token)
    if not current_user:
        error_msg = {"error": "Invalid or expired token"}
        utils.logger.error(f"Validation failed: {error_msg}")
        await websocket.send_text(json.dumps(error_msg))
        await websocket.close()
        return

    conn = None
    try:
        conn = await db.get_db_connection()
        userid = current_user["userid"]

        # 1. Validate script_type
        script_type = script_type.lower()
        if script_type not in ["playwright", "selenium"]:
            error_msg = {"error": "Script type must be 'playwright' or 'selenium'"}
            utils.logger.error(f"Validation failed: {error_msg}")
            await websocket.send_text(json.dumps(error_msg))
            await websocket.close()
            return

        # 2. Fetch projectid from testcase and normalize
        tc_project = await conn.fetchrow(
            "SELECT projectid FROM testcase WHERE testcaseid = $1",
            testcase_id
        )
        if not tc_project:
            error_msg = {"error": "Test case not found"}
            utils.logger.error(f"Error: {error_msg} for testcase_id: {testcase_id}")
            await websocket.send_text(json.dumps(error_msg))
            await websocket.close()
            return
        project_ids = _ensure_list_field(tc_project.get("projectid"))

        # 3. Verify user access (fetch user's assigned projects and check overlap in Python)
        user_proj_row = await conn.fetchrow("SELECT projectid FROM projectuser WHERE userid = $1", userid)
        if not user_proj_row:
            error_msg = {"error": "You are not authorized for this test case's project"}
            utils.logger.error(f"Error: {error_msg} for userid: {userid}, project_ids: {project_ids}")
            await websocket.send_text(json.dumps(error_msg))
            await websocket.close()
            return
        user_project_ids = set(_ensure_list_field(user_proj_row.get("projectid")))
        if not user_project_ids.intersection(set(project_ids)):
            error_msg = {"error": "You are not authorized for this test case's project"}
            utils.logger.error(f"Error: {error_msg} for userid: {userid}, project_ids: {project_ids}")
            await websocket.send_text(json.dumps(error_msg))
            await websocket.close()
            return

        # 4. Fetch script (stored as JSON string)
        script_row = await conn.fetchrow(
            "SELECT script FROM testscript WHERE testcaseid = $1",
            testcase_id
        )
        if not script_row or not script_row.get("script"):
            utils.logger.error(f"No script found for testcase_id: {testcase_id}, script_row: {script_row}")
            error_msg = {"error": "No script found for this test case"}
            await websocket.send_text(json.dumps(error_msg))
            await websocket.close()
            return
        script_json = script_row.get("script")
        try:
            script_data = json.loads(script_json) if isinstance(script_json, str) else script_json
            # support both formats: { "script": { "code": [...] } } or raw string code
            if isinstance(script_data, dict) and "script" in script_data:
                script_obj = script_data.get("script", {})
                script_content_lines = script_obj.get("code", [])
                if isinstance(script_content_lines, list):
                    script_content = '\n'.join(line for line in script_content_lines if line is not None)
                elif isinstance(script_obj.get("code"), str):
                    script_content = script_obj.get("code")
                else:
                    script_content = ""
            elif isinstance(script_data, str):
                script_content = script_data
            else:
                # Attempt to get 'code' keys
                script_content = script_data.get("code") if isinstance(script_data, dict) else ""
                if isinstance(script_content, list):
                    script_content = '\n'.join(script_content)
            if not script_content:
                raise ValueError("No script content found in stored script")
            utils.logger.debug(f"Retrieved script content (first 200 chars): {script_content[:200]}")
        except json.JSONDecodeError as e:
            utils.logger.error(f"Failed to parse script JSON: {str(e)}")
            error_msg = {"error": f"Invalid script JSON format: {str(e)}"}
            await websocket.send_text(json.dumps(error_msg))
            await websocket.close()
            return
        except ValueError as e:
            utils.logger.error(f"Script JSON error: {str(e)}")
            error_msg = {"error": str(e)}
            await websocket.send_text(json.dumps(error_msg))
            await websocket.close()
            return
        except Exception as e:
            utils.logger.error(f"Unexpected error processing script JSON: {str(e)}")
            error_msg = {"error": f"Unexpected error: {str(e)}"}
            await websocket.send_text(json.dumps(error_msg))
            await websocket.close()
            return

        # 5. Send initial status
        initial_response = models.ExecutionResponse(
            testcaseid=testcase_id,
            script_type=script_type,
            status="STARTED",
            logs=[models.ExecutionLog(message="Execution initialized", status="INFO")]
        )
        await websocket.send_text(json.dumps(initial_response.model_dump()))
        utils.logger.debug("Sent initial status")

        # 6. Execute script and stream logs
        result = None
        if script_type == "playwright":
            # Write temporary Python file with script content wrapped in Playwright runner
            with tempfile.NamedTemporaryFile(mode='w', suffix='.py', delete=False, encoding='utf-8') as temp_file:
                temp_file.write(f"""
import sys
from playwright.sync_api import sync_playwright
import io
import json
import traceback

def run_script():
    try:
        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(headless=False)
            except Exception:
                browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            original_stdout = sys.stdout
            sys.stdout = buffer = io.StringIO()
{utils.indent_block(script_content, '            ', skip_first_line=True)}
            output = buffer.getvalue()
            sys.stdout = original_stdout
            browser.close()
            return {{'status': 'SUCCESS', 'message': 'Script executed successfully', 'output': output}}
    except Exception as e:
        error_msg = 'Script execution failed: ' + traceback.format_exc()
        return {{'status': 'FAILED', 'message': error_msg}}

result = run_script()
print(json.dumps(result, ensure_ascii=False))
""")
                temp_file_path = temp_file.name

            process = subprocess.Popen(
                [sys.executable, temp_file_path],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding='utf-8',
                errors='replace'
            )

            # Inform client that execution started
            await websocket.send_text(json.dumps(models.ExecutionResponse(
                testcaseid=testcase_id,
                script_type=script_type,
                status="RUNNING",
                logs=[models.ExecutionLog(message="Executing saved script...", status="RUNNING")]
            ).model_dump()))

            stdout, stderr = process.communicate()
            utils.logger.debug(f"Subprocess stdout: {stdout}")
            utils.logger.debug(f"Subprocess stderr: {stderr}")
            if process.returncode != 0:
                utils.logger.error(f"Subprocess failed with return code {process.returncode}, stderr: {stderr}")
                result = {"status": "FAILED", "message": f"Subprocess error: {stderr or 'Unknown error'}"}
            else:
                try:
                    result = json.loads(stdout.strip()) if stdout.strip() else {"status": "FAILED", "message": "No output from subprocess"}
                except Exception:
                    result = {"status": "FAILED", "message": "Invalid subprocess output"}

            # send result log
            await websocket.send_text(json.dumps(models.ExecutionResponse(
                testcaseid=testcase_id,
                script_type=script_type,
                status="RUNNING",
                logs=[models.ExecutionLog(message=result.get("message", ""), status=result.get("status", "FAILED"))]
            ).model_dump()))

            # cleanup
            try:
                os.unlink(temp_file_path)
            except Exception:
                pass

        elif script_type == "selenium":
            def execute_selenium_script():
                try:
                    driver = webdriver.Chrome()
                    exec(script_content, {"driver": driver})
                    return {"status": "SUCCESS", "message": "Script executed successfully"}
                except Exception as e:
                    utils.logger.error(f"Selenium script execution failed: {str(e)}")
                    return {"status": "FAILED", "message": f"Script execution failed: {str(e)}"}
                finally:
                    try:
                        if 'driver' in locals():
                            driver.quit()
                    except Exception:
                        pass

            await websocket.send_text(json.dumps(models.ExecutionResponse(
                testcaseid=testcase_id,
                script_type=script_type,
                status="RUNNING",
                logs=[models.ExecutionLog(message="Executing saved script...", status="RUNNING")]
            ).model_dump()))

            # run in thread pool
            loop = asyncio.get_event_loop()
            with ThreadPoolExecutor(max_workers=1) as executor:
                fut = loop.run_in_executor(executor, execute_selenium_script)
                result = await fut

            await websocket.send_text(json.dumps(models.ExecutionResponse(
                testcaseid=testcase_id,
                script_type=script_type,
                status="RUNNING",
                logs=[models.ExecutionLog(message=result.get("message", ""), status=result.get("status", "FAILED"))]
            ).model_dump()))

        # 7. Finalize execution and save to execution table
        final_status = (result.get("status") if isinstance(result, dict) else "FAILED") or "FAILED"
        final_message = (result.get("message") if isinstance(result, dict) else str(result)) or "Execution completed"
        final_output = ""
        # If output is included as part of result, capture it
        if isinstance(result, dict) and "output" in result:
            final_output = result.get("output") or ""

        final_log = models.ExecutionLog(message="Execution completed", status="SUCCESS" if final_status == "SUCCESS" else "FAILED")
        final_response = models.ExecutionResponse(
            testcaseid=testcase_id,
            script_type=script_type,
            status="COMPLETED" if final_status == "SUCCESS" else "FAILED",
            logs=[final_log]
        )
        await websocket.send_text(json.dumps(final_response.model_dump()))
        utils.logger.debug("Sent completion status")

        # Generate unique exeid and save to execution table
        exeid = await utils.get_next_exeid(conn)
        datestamp = datetime.now().date()
        exetime = datetime.now().time()
        await conn.execute(
            """
            INSERT INTO execution (exeid, testcaseid, scripttype, datestamp, exetime, message, output, status)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            """,
            exeid, testcase_id, script_type, datestamp, exetime, final_message, final_output, final_log.status
        )

    except WebSocketDisconnect as e:
        utils.logger.error(f"Client disconnected for testcase {testcase_id}: {str(e)}")
    except HTTPException as e:
        utils.logger.error(f"HTTPException during execution for testcase {testcase_id}: {str(e)}")
        error_response = {
            "error": f"Execution failed: {str(e.detail)}",
            "status": "FAILED"
        }
        await websocket.send_text(json.dumps(error_response))
    except Exception as e:
        utils.logger.error(f"Execution failed for testcase {testcase_id}: {str(e)}")
        utils.logger.error(traceback.format_exc())
        error_response = {
            "error": f"Execution failed: {str(e)}",
            "status": "FAILED"
        }
        await websocket.send_text(json.dumps(error_response))
    finally:
        if conn:
            await conn.close()
        try:
            await websocket.close()
        except Exception:
            pass
        utils.logger.debug("WebSocket connection closed")


# -----------------------
# Get execution logs (SQLite-compatible)
# -----------------------
@router.get("/execution", response_model=List[Dict])
async def get_all_execution_logs(current_user: dict = Depends(get_current_any_user)):
    conn = None
    try:
        conn = await db.get_db_connection()
        userid = current_user["userid"]

        # 1. Get all project IDs the user is assigned to
        user_projects_row = await conn.fetchrow("SELECT projectid FROM projectuser WHERE userid = $1", userid)
        if not user_projects_row or not user_projects_row.get("projectid"):
            return []

        allowed_project_ids = _ensure_list_field(user_projects_row.get("projectid"))

        # 2. Get all test case IDs associated with the user's projects
        # Try using json_each to filter in SQL; otherwise fallback to fetching and filtering in Python
        try:
            testcases = await conn.fetch(
                """
                SELECT testcaseid FROM testcase
                WHERE EXISTS (
                    SELECT 1 FROM json_each(testcase.projectid) WHERE value IN (
                        SELECT value FROM (SELECT json_each.value AS value FROM json_each(?))
                    )
                )
                """,
                json.dumps(allowed_project_ids)
            )
            # The above is somewhat complex; if it fails in a given sqlite build, fall back below.
        except Exception:
            # Fallback: fetch all testcases and filter in Python
            all_testcases = await conn.fetch("SELECT testcaseid, projectid FROM testcase")
            filtered = []
            for r in all_testcases:
                t_proj = _ensure_list_field(r.get("projectid"))
                if set(allowed_project_ids) & set(t_proj):
                    filtered.append(r.get("testcaseid"))
            testcases = [{"testcaseid": tid} for tid in filtered]

        if not testcases:
            return []

        accessible_testcase_ids = [tc["testcaseid"] for tc in testcases]

        # 3. Fetch execution logs for all accessible test cases
        # Build placeholders for IN query
        placeholders = ",".join("?" for _ in accessible_testcase_ids)
        # We'll use an explicit sqlite query here because our wrapper converts $n but using ? is simpler for variable-length IN
        # Use conn._conn (aiosqlite.Connection) if available; otherwise use wrapper.fetch with `?` placeholders by constructing a raw query.
        # Our wrapper's fetch uses self._conn.execute(sql, args), so passing '?' placeholders works.
        query = f"""
            SELECT exeid, testcaseid, scripttype, datestamp, exetime, message, output, status
            FROM execution
            WHERE testcaseid IN ({placeholders})
            ORDER BY datestamp DESC, exetime DESC
        """

        logs = await conn.fetch(query, *accessible_testcase_ids)
        return [dict(log) for log in logs]

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error fetching execution logs: {str(e)}")
    finally:
        if conn:
            await conn.close()


# -----------------------
# Execute uploaded code and stream logs
# -----------------------
@router.post("/execute-code")
async def execute_code(file: UploadFile, script_type: str, token: str = Depends(get_current_any_user)):
    try:
        # Validate file
        if not file.filename.endswith((".py", ".java")):
            raise HTTPException(status_code=400, detail="Invalid file format. Use .py or .java")

        # Create temporary file to store uploaded code
        with tempfile.NamedTemporaryFile(delete=False, suffix=file.filename[-3:]) as temp_file:
            temp_file.write(await file.read())
            temp_file_path = temp_file.name

        # Determine language and execution command
        if file.filename.endswith(".py"):
            lang = "python"
            if script_type.lower() not in ["playwright", "selenium"]:
                raise HTTPException(status_code=400, detail="Invalid script_type. Use 'playwright' or 'selenium'")
            # Ensure required libraries are available
            required_libs = {"playwright": "playwright", "selenium": "selenium"}
            try:
                __import__(required_libs[script_type.lower()])
            except ImportError:
                raise HTTPException(status_code=500, detail=f"Missing {script_type} library. Install it first.")
            cmd = [sys.executable, temp_file_path]
        elif file.filename.endswith(".java"):
            lang = "java"
            # Compile and run Java (assumes JDK is installed and class name matches filename without .java)
            class_name = os.path.splitext(file.filename)[0]
            compile_cmd = ["javac", temp_file_path]
            run_cmd = ["java", class_name]
            subprocess.run(compile_cmd, check=True, capture_output=True, text=True)
            cmd = run_cmd
        else:
            raise HTTPException(status_code=500, detail="Unsupported language")

        def generate_logs():
            process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            while True:
                output = process.stdout.readline()
                error = process.stderr.readline()
                if output:
                    timestamp = datetime.now().strftime("%H:%M:%S")
                    yield f"[{timestamp}] {output.strip()}\n"
                if error:
                    timestamp = datetime.now().strftime("%H:%M:%S")
                    yield f"[{timestamp}] ERROR: {error.strip()}\n"
                if process.poll() is not None:
                    break
            # Ensure all remaining output is sent
            for line in process.stdout:
                timestamp = datetime.now().strftime("%H:%M:%S")
                yield f"[{timestamp}] {line.strip()}\n"
            for line in process.stderr:
                timestamp = datetime.now().strftime("%H:%M:%S")
                yield f"[{timestamp}] ERROR: {line.strip()}\n"
            try:
                os.unlink(temp_file_path)
            except Exception:
                pass

        return StreamingResponse(generate_logs(), media_type="text/plain")

    except HTTPException:
        raise
    except subprocess.CalledProcessError as e:
        utils.logger.error(f"Execution failed: {e}")
        raise HTTPException(status_code=500, detail=f"Execution failed: {e.stderr}")
    except Exception as e:
        utils.logger.error(f"Unexpected error: {e}")
        raise HTTPException(status_code=500, detail=f"Unexpected error: {e}")
