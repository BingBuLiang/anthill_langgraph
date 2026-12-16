"""Shared abstention and finish calls for offline diagnosis tests."""


ABSTAIN = (
    "save_diagnosis",
    {
        "kind": "ABSTAIN",
        "reason": "Independent support is unavailable.",
    },
)


def finish(feedback):
    return "finish_diagnosis", {"note": "No complete diagnosis.", "results": [feedback[0]["result"]]}
