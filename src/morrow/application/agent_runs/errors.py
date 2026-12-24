"""Failures shared by AgentRun preparation and its callers."""


class AgentRunPreparationError(RuntimeError):
    """A prepared run cannot be assembled from the available evidence."""
