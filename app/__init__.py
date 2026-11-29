
import os

# Third-party libraries must opt out before they are imported. Ultralytics
# disables online checks, package update lookups and analytics when this is set.
os.environ.setdefault("YOLO_OFFLINE", "1")
