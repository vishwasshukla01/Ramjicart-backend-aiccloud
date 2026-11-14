import os
from pathlib import Path

from django.conf import settings
from django.core.files import File
from django.core.management.base import BaseCommand
from django.core.files.storage import FileSystemStorage
from django.core.files.storage import storages


class Command(BaseCommand):
    help = "Copy local MEDIA_ROOT files to R2 without deleting local files."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Report planned copies without uploading.")

    def handle(self, *args, **options):
        if not getattr(settings, "R2_ENABLED", False):
            self.stdout.write("R2 enabled nahi hai ya target source ke barabar hai, kuch copy nahi hua")
            return
        media_root = Path(settings.MEDIA_ROOT)
        if not media_root.is_dir():
            self.stdout.write("Copied: 0; skipped: 0; failed: 0 (MEDIA_ROOT does not exist).")
            return
        target = storages["default"]
        target_location = getattr(target, "location", None)
        if target_location is not None and Path(target_location).resolve() == media_root.resolve():
            self.stdout.write("R2 enabled nahi hai ya target source ke barabar hai, kuch copy nahi hua")
            return
        source_storage = FileSystemStorage(location=media_root)
        copied = skipped = failed = planned = 0
        for root, _directories, filenames in os.walk(media_root):
            for filename in filenames:
                source = Path(root) / filename
                key = source.relative_to(media_root).as_posix()
                try:
                    if target.exists(key):
                        skipped += 1
                    elif options["dry_run"]:
                        planned += 1
                    else:
                        with source_storage.open(key, "rb") as local_file:
                            target.save(key, File(local_file), max_length=255)
                        copied += 1
                except Exception:
                    failed += 1
                    self.stderr.write(f"Failed {key}; see server logs for details.")
        summary = f"Copied: {copied}; skipped: {skipped}; failed: {failed}."
        if options["dry_run"]:
            summary += f" Would copy: {planned}."
        self.stdout.write(summary)
