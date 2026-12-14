APP_NAME = "ImageArchiver"
APP_BASE_VERSION = "2.7.2.8"
APP_BUILD_DATE = "20261214"
APP_VERSION = f"{APP_BASE_VERSION}-{APP_BUILD_DATE}"
ARCHIVE_FORMAT = "image-archiver-7z"
ARCHIVE_FORMAT_VERSION = "1.0"
MANIFEST_SCHEMA_VERSION = 1

PAYLOAD_TAR = "payload.tar"
PAYLOAD_PCF = "payload.pcf"
PAYLOAD_SREP = "payload.srep"
MANIFEST_NAME = "manifest.sqlite"
RESTORE_README_NAME = "RESTORE.txt"
WORK_ARCHIVE_NAME = "archive.work.7z"

DEFAULT_7Z_ARGS = ["-t7z", "-mx=9", "-m0=LZMA2", "-ms=on"]
DEFAULT_PRECOMP_ARGS = ["-cn", "-intense"]
DEFAULT_SREP_ARGS = ["-m3f", "-a2"]

VOLUME_FORMAT = "image-archiver-volumes"
VOLUME_FORMAT_VERSION = 1
