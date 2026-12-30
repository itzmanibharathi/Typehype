# database.py
import os
from dotenv import load_dotenv
from pymongo import MongoClient
import certifi  # Fixes SSL handshake error

ENV_PATH = os.path.join(os.path.dirname(__file__), ".env")
load_dotenv(dotenv_path=ENV_PATH)
load_dotenv()

MONGO_URI = os.getenv("MONGO_URI")
if not MONGO_URI:
    raise ValueError("MONGO_URI required in .env")

# Fixed connection with certifi
client = MongoClient(MONGO_URI, tlsCAFile=certifi.where())
db = client["rag_system"]

users = db["users"]
documents = db["documents"]  # Tracks uploaded files per user
vector_chunks = db["vector_chunks"]  # Stores chunk text, metadata, and 1024-dim embeddings
