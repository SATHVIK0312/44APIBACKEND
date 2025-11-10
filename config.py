# Database connection details
import os
from dotenv import load_dotenv

load_dotenv()

DB_URL = os.environ.get("DATABASE_URL") or "sqlite:///C:/Users/R_TEJA/Downloads/Database1vscode/temp1.db"


# JWT Configuration
SECRET_KEY = "your-super-secret-key-change-in-production"  # Change this in production
ALGORITHM = "HS256"

# Gemini API Key
GEMINI_API_KEY = "AIzaSyA6aBT7pUz78alPEQs_ZZJPw04S0nDQHoc"  # Your provided key