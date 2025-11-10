from pydantic import BaseModel
from typing import Optional, List
from datetime import date, datetime

# ------------------------------------------------------------------
# Response Model for Test Execution
# ------------------------------------------------------------------
class ExecutionLog(BaseModel):
    timestamp: str
    message: str
    status: str  # "INFO", "ERROR", "SUCCESS"

class ExecutionResponse(BaseModel):
    testcaseid: str
    script_type: str
    status: str  # "STARTED", "RUNNING", "COMPLETED", "FAILED"

# ------------------------------------------------------------------
# Response Model for Test Script Upload
# ------------------------------------------------------------------
class TestScriptResponse(BaseModel):
    testcaseid: str
    projectid: str
    message: str

# ------------------------------------------------------------------
# Response Models for Project & Test Case Endpoints
# ------------------------------------------------------------------
class ProjectInfo(BaseModel):
    projectid: str
    title: str
    startdate: date
    projecttype: str
    description: Optional[str]

class TestCaseInfo(BaseModel):
    testcaseid: str
    testdesc: str
    pretestid: Optional[str]
    prereq: Optional[str]
    tag: List[str]
    projectid: List[str]

class TestStepInfo(BaseModel):
    testcaseid: str
    steps: List[str]
    args: List[str]
    stepnum: int

class ExecutionLog(BaseModel):
    timestamp: str = datetime.now().isoformat()
    message: str
    status: str  # "INFO", "RUNNING", "SUCCESS", "FAILED", "ERROR"

class ExecutionResponse(BaseModel):
    testcaseid: str
    script_type: str  # "playwright" or "selenium"
    status: str  # "STARTED", "RUNNING", "COMPLETED", "FAILED"
    logs: List[ExecutionLog] = []

# ------------------------------------------------------------------
# Pydantic Response Models for /me
# ------------------------------------------------------------------
class StepResponse(BaseModel):
    steps: List[str]
    args: List[str]
    stepnum: int

class TestCaseWithSteps(BaseModel):
    testcaseid: str
    testdesc: str
    pretestid: Optional[str]
    prereq: Optional[str]
    tag: List[str]
    projectid: List[str]
    steps: StepResponse

class ProjectWithTestCases(BaseModel):
    projectid: str
    title: str
    startdate: date
    projecttype: str
    description: str
    testcases: List[TestCaseWithSteps]

class UserDashboardResponse(BaseModel):
    userid: str
    role: str
    projects: List[ProjectWithTestCases]

# Pydantic model for user input
class UserCreate(BaseModel):
    name: str
    mail: str
    password: str
    role: str  # Expected format: "role-1", "role-2", etc.

# Pydantic model for user response
class UserResponse(BaseModel):
    name: str
    mail: str
    userid: str
    role: str

# Pydantic model for login input (using 'username' as 'name' for login)
class LoginCreate(BaseModel):
    username: str  # This maps to 'name' in the user table
    password: str

# Pydantic model for project creation input
class ProjectCreate(BaseModel):
    title: str
    startdate: date
    projecttype: str
    description: str

# Pydantic model for single assignment input
class AssignmentCreate(BaseModel):
    userid: str
    projectids: List[str]

# Pydantic model for project details/response
class ProjectResponse(BaseModel):
    projectid: str
    title: str
    startdate: date
    projecttype: str
    description: str

# Pydantic model for assignment response
class AssignmentResponse(BaseModel):
    userid: str
    projectids: List[str]

# Pydantic model for bulk response
class BulkAssignmentResponse(BaseModel):
    message: str
    assigned: List[AssignmentResponse]

# Pydantic model for testcase creation input
class TestCaseCreate(BaseModel):
    testdesc: str
    pretestid: str
    prereq: str
    tag: List[str]
    projectid: List[str]

class TestStepResponse(BaseModel):
    testcaseid: str
    steps: List[str]
    args: List[str]
    stepnum: int

class BulkTestCaseResponse(BaseModel):
    testcaseid: str
    message: str
    steps_saved: int

class BulkUploadResponse(BaseModel):
    message: str
    testcases_created: int
    total_steps: int

# Pydantic model for testcase response
class TestCaseResponse(BaseModel):
    testcaseid: str
    testdesc: str
    pretestid: str
    prereq: str
    tag: List[str]
    projectid: List[str]

# Pydantic model for login response (updated with token)
class LoginResponse(BaseModel):
    userid: str
    role: str
    token: str
    projects: List[ProjectResponse]

# Define response models
class TestPlanStep(BaseModel):
    step_desc: str
    step_args: str

class TestPlanResponse(BaseModel):
    testcaseid: str
    testdesc: str
    steps: List[TestPlanStep]