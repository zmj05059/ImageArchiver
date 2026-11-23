import io
import tarfile

import pytest

from image_archiver.errors import IntegrityError
from image_archiver.operation import OperationContext
from image_archiver.safe_tar import validate_tar_for_restore


@pytest.mark.parametrize("names", [["../escape"], ["root/C:bad"], ["root/CON.txt"], ["root/a", "root/A"], ["root/a", "other/b"], ["root/a/../b"]])
def test_reject_unsafe_members(tmp_path, names):
    path = tmp_path / "bad.tar"
    with tarfile.open(path, "w") as archive:
        for name in names:
            item = tarfile.TarInfo(name)
            item.size = 1
            archive.addfile(item, io.BytesIO(b"x"))
    with pytest.raises(IntegrityError):
        validate_tar_for_restore(path, OperationContext(echo=False))


def test_reject_links_and_accept_unicode(tmp_path):
    path = tmp_path / "good.tar"
    with tarfile.open(path, "w") as archive:
        item = tarfile.TarInfo("相册/图片.txt")
        item.size = 1
        archive.addfile(item, io.BytesIO(b"x"))
    validate_tar_for_restore(path, OperationContext(echo=False))
    with tarfile.open(path, "w") as archive:
        item = tarfile.TarInfo("root/link")
        item.type = tarfile.SYMTYPE
        item.linkname = "../outside"
        archive.addfile(item)
    with pytest.raises(IntegrityError):
        validate_tar_for_restore(path, OperationContext(echo=False))
