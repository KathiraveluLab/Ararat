struct ReusePolicy(Copyable, Movable):
    """Whether the saved result of a service may stand in for running it again."""

    var enabled: Bool
    var files: String  # JSON list of the files the service reads besides its input, or "".

    def __init__(out self, enabled: Bool = False, files: String = ""):
        self.enabled = enabled
        self.files = files
