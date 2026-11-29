import subprocess
import sys
from pathlib import Path


def test_hub_without_calendars_defers_image_and_calendar_libraries(tmp_path):
    script = """
import sys
from pathlib import Path
from unittest.mock import patch
from backend.config import Settings
with patch.object(sys, 'frozen', True, create=True):
    from backend.main import create_app
app = create_app(Settings(), data_dir=Path(sys.argv[1]))
assert not {'PIL.Image', 'caldav', 'lxml.etree'}.intersection(sys.modules)
from backend.deck_icons import read_image
data = Path('frontend/public/icon-512.png').read_bytes()
assert read_image(data, "icon.png") == (data, "png")
assert 'PIL.Image' in sys.modules
"""
    subprocess.run([sys.executable, "-B", "-c", script, str(tmp_path)], check=True,
                   cwd=Path(__file__).resolve().parents[2])
