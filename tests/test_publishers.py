import pytest

from dev_troupe.publishers import PullRequestPublishError, _github_repository


@pytest.mark.parametrize(
    ("locator", "expected"),
    [
        ("https://github.com/example/project.git", "example/project"),
        ("ssh://git@github.com/example/project.git", "example/project"),
        ("git@github.com:example/project.git", "example/project"),
    ],
)
def test_github_repository_locator(locator: str, expected: str) -> None:
    assert _github_repository(locator) == expected


def test_publisher_rejects_non_github_repository() -> None:
    with pytest.raises(PullRequestPublishError, match="requires GitHub"):
        _github_repository("https://git.example.com/example/project.git")
