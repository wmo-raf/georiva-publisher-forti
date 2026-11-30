"""Where a publication's admin pages are, for whatever needs to link to one.

Built with ``reverse`` and nothing else, so models, events and the panels can
link to a page without importing the views that serve it (``wagtail_hooks``
registers them).
"""

from django.urls import reverse

#: The snippet viewset's URL namespace.
SNIPPET = "wagtailsnippets_georiva_publisher_forti_fortipublication"


def inspect_url(publication) -> str:
    """The publication's home, where every save of it returns to."""
    return reverse(f"{SNIPPET}:inspect", args=[publication.pk])


def build_url(attempt) -> str:
    """One attempt's build page."""
    return reverse("forti_publication_build", args=[attempt.publication_id, attempt.pk])


def progress_url(attempt) -> str:
    """What a page watching a running attempt polls."""
    return reverse("forti_publication_build_progress", args=[attempt.publication_id, attempt.pk])
