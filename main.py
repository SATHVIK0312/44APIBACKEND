from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from contextlib import asynccontextmanager
from .database import lifespan
from .routers import users, projects, testcases, executions, testplans, scripts

app = FastAPI(title="User Management API", description="API to manage users and projects with auto-generated IDs based on roles", version="1.0.0")

# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:8003", "http://127.0.0.1:8003"],  # Allow your frontend origin
    allow_credentials=True,
    allow_methods=["*"],  # Allow all methods
    allow_headers=["*"],  # Allow all headers
)

# Startup and shutdown events for connection pool (optional, but good practice)
app.router.lifespan_context = lifespan

# Include routers
app.include_router(users.router, prefix="")
app.include_router(projects.router, prefix="")
app.include_router(testcases.router, prefix="")
app.include_router(executions.router, prefix="")
app.include_router(testplans.router, prefix="")
app.include_router(scripts.router, prefix="")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8002, log_level="debug")