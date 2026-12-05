import os


def _bool(name, default):
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


MUSIC_DIR = os.getenv("MUSIC_DIR", "/music")
DATA_DIR = os.getenv("DATA_DIR", "/data")
DB_PATH = os.path.join(DATA_DIR, "music-fixer.db")

# Режим "само предлага": нищо не се пише по файловете, докато не натиснеш "Приложи"
DRY_RUN = _bool("DRY_RUN", True)

SCAN_INTERVAL = int(os.getenv("SCAN_INTERVAL", "3600"))          # сек между сканирания
SHAZAM_DELAY = float(os.getenv("SHAZAM_DELAY", "8"))             # сек между заявки към Shazam
MB_RECHECK_INTERVAL = int(os.getenv("MB_RECHECK_INTERVAL", "21600"))  # проверка дали албумите вече са в MB
EXTENSIONS = tuple(e.strip().lower() for e in os.getenv("EXTENSIONS", ".mp3,.flac").split(","))

ACOUSTID_API_KEY = os.getenv("ACOUSTID_API_KEY", "")    # app key: https://acoustid.org/new-application
ACOUSTID_USER_KEY = os.getenv("ACOUSTID_USER_KEY", "")  # user key: https://acoustid.org/api-key (за изпращане)
ACOUSTID_MIN_SCORE = float(os.getenv("ACOUSTID_MIN_SCORE", "0.90"))

MB_CONTACT = os.getenv("MB_CONTACT", "music-fixer@example.com")
USER_AGENT = f"music-fixer/0.1 ( {MB_CONTACT} )"

DISCOGS_TOKEN = os.getenv("DISCOGS_TOKEN", "").strip()   # https://www.discogs.com/settings/developers

HARMONY_URL = os.getenv("HARMONY_URL", "https://harmony.pulsewidth.org.uk").rstrip("/")

LIDARR_URL = os.getenv("LIDARR_URL", "").rstrip("/")
LIDARR_API_KEY = os.getenv("LIDARR_API_KEY", "")
LIDARR_COMMAND = os.getenv("LIDARR_COMMAND", "RescanFolders")

RENAME = _bool("RENAME", True)
RENAME_PATTERN = os.getenv("RENAME_PATTERN", "{artist} - {title}")

# Колко секунди разлика в дължината се приема за сигурно съвпадение
DURATION_TOLERANCE = float(os.getenv("DURATION_TOLERANCE", "4"))

WORKERS = max(1, int(os.getenv("WORKERS", "3")))   # паралелни нишки (по папка всяка)
