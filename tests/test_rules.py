from hlsync.gitignore import GitIgnores
from hlsync.rules import RuleSet, SyncRule


def test_folder_exclusion_covers_contents_without_a_rule_of_their_own(tmp_path):
    (tmp_path / ".gitignore").write_text("vendor/\n")
    rules = RuleSet(
        (
            SyncRule(1, "exclude", "cache*"),
            SyncRule(2, "include", "cache-dir/keep.txt"),
            SyncRule(3, "include", "vendor"),
            SyncRule(4, "exclude", "private*", "remote"),
        ),
        gitignores=GitIgnores(tmp_path),
    )
    # A wildcard matches only the folder, yet its contents stay excluded when a
    # command starts inside it.
    assert rules.excludes("cache-dir", is_directory=True)
    assert rules.excludes("cache-dir/sub/a.txt")
    assert not rules.excludes("cache-dir/keep.txt")
    assert rules.excludes("private-dir/a.txt", target="remote")
    assert not rules.excludes("private-dir/a.txt")
    # An include on the folder itself does not override Git ignores inside it.
    assert not rules.excludes("vendor", is_directory=True)
    assert rules.excludes("vendor/lib.js")
