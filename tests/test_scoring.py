import pytest

import scoring


@pytest.mark.parametrize("platform, title, tags, expected", [
    ("github", "Old API removed", "breaking", "medium"),
    ("apple", "New rule", "breaking", "high"),
    ("vercel", "New rule", "security", "low"),
    ("apple", "WWDC is here", "", "low"),
    ("expo", "Hello", "", "low"),
])
def test_keyword_importance(platform, title, tags, expected):
    assert scoring.importance(scoring.score(platform, title, tags)) == expected
