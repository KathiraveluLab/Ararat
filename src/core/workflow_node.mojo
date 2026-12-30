from std.collections import Dict, List
from src.core.reuse_policy import ReusePolicy
from src.core.run_policy import RunPolicy
from src.core.service import DEFAULT_BANDWIDTH_MBPS, DEFAULT_CPU, DEFAULT_MEMORY_MB, Service

struct WorkflowNode(Copyable, Movable):
    var id: Int
    var name: String
    var platform: String
    var image: String
    var join_mode: String
    var retry_on_worker_loss: Bool
    var json_io: Bool
    var json_input: String  # JSON text a json_io service reads until a producer has delivered, or "".
    var json_fields: String  # JSON object of field name -> type that the output must have, or "".
    var run_policy: RunPolicy
    var cpu: Float64        # What the service needs from its host, see service().
    var memory: Float64     # MB
    var bandwidth: Float64  # Mbps
    var arguments: String  # JSON list of the arguments the service is started with, or "".
    var parameters: String  # JSON object of the workflow parameters this node uses, or "".
    var reuse: ReusePolicy
    var contextual_variables: Dict[String, Float64]
    
    def __init__(
        out self,
        id: Int,
        name: String,
        platform: String = "",
        image: String = "",
        join_mode: String = "ALL",
        retry_on_worker_loss: Bool = False,
        json_io: Bool = False,
        json_input: String = "",
        json_fields: String = "",
        run_policy: RunPolicy = RunPolicy(),
        cpu: Float64 = DEFAULT_CPU,
        memory: Float64 = DEFAULT_MEMORY_MB,
        bandwidth: Float64 = DEFAULT_BANDWIDTH_MBPS,
        arguments: String = "",
        parameters: String = "",
        reuse: ReusePolicy = ReusePolicy(),
    ):
        self.id = id
        self.name = name
        self.platform = platform
        self.image = image
        self.join_mode = join_mode
        self.retry_on_worker_loss = retry_on_worker_loss
        self.json_io = json_io
        self.json_input = json_input
        self.json_fields = json_fields
        self.run_policy = run_policy.copy()
        self.cpu = cpu
        self.memory = memory
        self.bandwidth = bandwidth
        self.arguments = arguments
        self.parameters = parameters
        self.reuse = reuse.copy()
        self.contextual_variables = Dict[String, Float64]()
        
    def __copyinit__(out self, other: Self):
        self.id = other.id
        self.name = other.name
        self.platform = other.platform
        self.image = other.image
        self.join_mode = other.join_mode
        self.retry_on_worker_loss = other.retry_on_worker_loss
        self.json_io = other.json_io
        self.json_input = other.json_input
        self.json_fields = other.json_fields
        self.run_policy = other.run_policy.copy()
        self.cpu = other.cpu
        self.memory = other.memory
        self.bandwidth = other.bandwidth
        self.arguments = other.arguments
        self.parameters = other.parameters
        self.reuse = other.reuse.copy()
        self.contextual_variables = other.contextual_variables.copy()

    def __moveinit__(out self, owned other: Self):
        self.id = other.id
        self.name = other.name
        self.platform = other.platform^
        self.image = other.image^
        self.join_mode = other.join_mode^
        self.retry_on_worker_loss = other.retry_on_worker_loss
        self.json_io = other.json_io
        self.json_input = other.json_input^
        self.json_fields = other.json_fields^
        self.run_policy = other.run_policy^
        self.cpu = other.cpu
        self.memory = other.memory
        self.bandwidth = other.bandwidth
        self.arguments = other.arguments^
        self.parameters = other.parameters^
        self.reuse = other.reuse^
        self.contextual_variables = other.contextual_variables^

    def copy(self) -> Self:
        var res = WorkflowNode(
            self.id, self.name, self.platform, self.image, self.join_mode, self.retry_on_worker_loss,
            self.json_io, self.json_input, self.json_fields, self.run_policy,
            self.cpu, self.memory, self.bandwidth, self.arguments, self.parameters, self.reuse,
        )
        res.contextual_variables = self.contextual_variables.copy()
        return res^

    def service(self) -> Service:
        """The node as the placement heuristics see it."""
        return Service(self.id, self.name, self.cpu, self.memory, self.bandwidth)

    def update_context(mut self, key: String, value: Float64):
        self.contextual_variables[key] = value
        
    def get_context(self, key: String) -> Float64:
        return self.contextual_variables.get(key, 0.0)

    def process(mut self, input_vars: Dict[String, Float64]) -> Dict[String, Float64]:
        print("   [Service]", self.name, "processing iteration data...")
        # Merge incoming input variables into contextual variables
        var output = self.contextual_variables.copy()
        output["processed_timestamp"] = 1.0
        return output^


