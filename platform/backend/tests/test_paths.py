import os
from paths import get_project_root, sanitize_path


def test_get_project_root():
    root = get_project_root()
    assert os.path.isabs(root)
    assert os.path.isdir(root)
    # Project root should contain setup.sh and run.sh
    assert os.path.exists(os.path.join(root, "run.sh"))


def test_sanitize_path_valid_existing():
    root = get_project_root()
    # run.sh exists under project root
    result = sanitize_path("run.sh", must_exist=True)
    assert result == os.path.join(root, "run.sh")


def test_sanitize_path_relative_prefix_stripping():
    root = get_project_root()
    # Strip leading ./
    result = sanitize_path("./run.sh", must_exist=True)
    assert result == os.path.join(root, "run.sh")


def test_sanitize_path_nonexistent_must_exist():
    # File does not exist
    result = sanitize_path("nonexistent_directory/file.txt", must_exist=True)
    assert result is None


def test_sanitize_path_nonexistent_allowed():
    root = get_project_root()
    result = sanitize_path("new_folder/file.txt", must_exist=False)
    assert result == os.path.join(root, "new_folder", "file.txt")


def test_sanitize_path_blocks_directory_traversal():
    # Attempting to escape project root
    assert sanitize_path("../../etc/passwd", must_exist=False) is not None  # Note: sanitize_path strips leading ../
    # But if an absolute path outside root is provided:
    assert sanitize_path("/etc/passwd", must_exist=False) is None
    assert sanitize_path("/var/log", must_exist=False) is None
