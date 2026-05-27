import sys
import os

# Add the project root to path so app.py and templates/ are found
root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, root)

# Tell Flask where to find templates (they're in root/templates, not api/templates)
os.environ.setdefault('FLASK_TEMPLATE_FOLDER', os.path.join(root, 'templates'))

from app import app

# Set template folder explicitly
app.template_folder = os.path.join(root, 'templates')

# Vercel looks for a variable named 'app' at module level
# This is the WSGI app
