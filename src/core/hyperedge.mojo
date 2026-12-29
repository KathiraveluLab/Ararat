from std.collections import List


struct Hyperedge(Copyable, Movable):
    var id: Int
    var label: String
    var source_id: Int
    var source_ids: List[Int]
    var destination_ids: List[Int]
    var is_blocking: Bool
    var is_feedback: Optional[Bool]
    var until: String  # JSON text of the goal that ends the loop this hyperedge closes, or "".
    var max_rounds: Int  # Ends that loop after this many rounds. 0 means no limit.

    def __init__(
        out self,
        id: Int,
        label: String,
        source_id: Int,
        destination_ids: List[Int],
        is_blocking: Bool = True,
        is_feedback: Optional[Bool] = None,
        until: String = "",
        max_rounds: Int = 0,
    ):
        self.id = id
        self.label = label
        self.source_id = source_id
        self.source_ids = List[Int]()
        self.source_ids.append(source_id)
        self.destination_ids = destination_ids.copy()
        self.is_blocking = is_blocking
        self.is_feedback = is_feedback
        self.until = until
        self.max_rounds = max_rounds

    def __init__(
        out self,
        id: Int,
        label: String,
        source_ids: List[Int],
        destination_ids: List[Int],
        is_blocking: Bool = True,
        is_feedback: Optional[Bool] = None,
        until: String = "",
        max_rounds: Int = 0,
    ):
        self.id = id
        self.label = label
        self.source_ids = source_ids.copy()
        self.source_id = source_ids[0] if len(source_ids) > 0 else -1
        self.destination_ids = destination_ids.copy()
        self.is_blocking = is_blocking
        self.is_feedback = is_feedback
        self.until = until
        self.max_rounds = max_rounds

    def __copyinit__(out self, other: Self):
        self.id = other.id
        self.label = other.label
        self.source_id = other.source_id
        self.source_ids = other.source_ids.copy()
        self.destination_ids = other.destination_ids.copy()
        self.is_blocking = other.is_blocking
        self.is_feedback = other.is_feedback
        self.until = other.until
        self.max_rounds = other.max_rounds

    def __moveinit__(out self, owned other: Self):
        self.id = other.id
        self.label = other.label^
        self.source_id = other.source_id
        self.source_ids = other.source_ids^
        self.destination_ids = other.destination_ids^
        self.is_blocking = other.is_blocking
        self.is_feedback = other.is_feedback
        self.until = other.until^
        self.max_rounds = other.max_rounds

    def copy(self) -> Self:
        var res = Hyperedge(
            self.id,
            self.label,
            self.source_ids.copy(),
            self.destination_ids.copy(),
            self.is_blocking,
            self.is_feedback,
            self.until,
            self.max_rounds,
        )
        return res^

    def has_source(self, node_id: Int) -> Bool:
        for i in range(len(self.source_ids)):
            if self.source_ids[i] == node_id:
                return True
        return False

    def display(mut self):
        var src_str: String = ""
        for i in range(len(self.source_ids)):
            src_str += String(self.source_ids[i]) + " "
        var dest_str: String = ""
        for i in range(len(self.destination_ids)):
            dest_str += String(self.destination_ids[i]) + " "
        var sync_type = String("Synchronous") if self.is_blocking else String("Asynchronous")
        var tail_disp = "{" + src_str + "}" if len(self.source_ids) > 1 else String(self.source_id)
        print("Hyperedge [" + self.label + "] (" + sync_type + "): " + tail_disp + " -> {" + dest_str + "}")
