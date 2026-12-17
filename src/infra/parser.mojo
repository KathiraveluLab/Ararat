from std.python import Python
from src.core.workflow_node import WorkflowNode
from src.core.hyperedge import Hyperedge
from std.collections import List


def _contains_node_id(ids: List[Int], target: Int) -> Bool:
    for i in range(len(ids)):
        if ids[i] == target:
            return True
    return False

struct WorkflowParser:
    """
    Infrastructure Layer: Parses visual or JSON workflow definitions into the DHG structure.
    Implements Algorithm 1: parse(workflow) -> wfRepresentation with strict input validation.
    """
    
    def __init__(out self):
        pass

    def _validate_image_name(self, image: String) raises:
        """
        Validates image name to ensure no malicious shell injection characters exist.
        """
        var forbidden = List[String]()
        forbidden.append(";")
        forbidden.append("&")
        forbidden.append("|")
        forbidden.append("`")
        forbidden.append("$")
        forbidden.append("(")
        forbidden.append(")")
        forbidden.append("<")
        forbidden.append(">")
        forbidden.append("\n")
        forbidden.append("\r")
        for i in range(len(forbidden)):
            if forbidden[i] in image:
                raise Error("[Parser Error] Malicious character '" + forbidden[i] + "' detected in image name: " + image)


    def load_nodes_from_yaml(mut self, yaml_path: String) raises -> List[WorkflowNode]:
        """
        Loads and validates node definitions from a YAML workflow file.
        """
        var yaml = Python.import_module("yaml")
        var builtins = Python.import_module("builtins")
        var os = Python.import_module("os")
        
        if not os.path.exists(yaml_path):
            raise Error("[Parser Error] Workflow file not found: " + yaml_path)

        print("[Parser] Loading nodes from: " + yaml_path)
        
        var f = builtins.open(yaml_path, "r")
        var data = yaml.safe_load(f)
        f.close()
        
        if data is None or not builtins.isinstance(data, builtins.dict):
            raise Error("[Parser Error] Invalid YAML structure in file: " + yaml_path)

        if "nodes" not in data or data["nodes"] is None:
            raise Error("[Parser Error] Missing required 'nodes' section in workflow file: " + yaml_path)

        var nodes = List[WorkflowNode]()
        var seen_node_ids = List[Int]()
        var yaml_nodes = data["nodes"]
        if not builtins.isinstance(yaml_nodes, builtins.list):
            raise Error("[Parser Error] 'nodes' section must be a list in workflow file: " + yaml_path)
        
        for i in range(len(yaml_nodes)):

            var y_node = yaml_nodes[i]
            if "id" not in y_node:
                raise Error("[Parser Error] Node at index " + String(i) + " is missing required field 'id'")
            if "name" not in y_node:
                raise Error("[Parser Error] Node at index " + String(i) + " is missing required field 'name'")
            
            var id_val: Int
            try:
                id_val = atol(String(y_node["id"]))
            except:
                raise Error("[Parser Error] Node ID must be a numeric integer, got: " + String(y_node["id"]))

                
            for j in range(len(seen_node_ids)):
                if seen_node_ids[j] == id_val:
                    raise Error("[Parser Error] Duplicate Node ID found: " + String(id_val))
            seen_node_ids.append(id_val)
            
            var name = String(y_node["name"])
            var platform = String(y_node.get("platform", ""))
            var image = String(y_node.get("image", ""))
            var join_mode = String(y_node.get("join_mode", "ALL")).upper()

            if join_mode != "ALL" and join_mode != "ANY":
                raise Error("[Parser Error] Unsupported join_mode '" + join_mode + "' for node ID " + String(id_val))
            
            if platform != "" and platform != "local" and platform != "docker" and platform != "singularity" and platform != "apptainer":
                raise Error("[Parser Error] Unsupported platform '" + platform + "' for node ID " + String(id_val))
                
            self._validate_image_name(image)
            
            print("   -> Node " + String(id_val) + ": " + name +
                  " [" + platform + "] " + image)
            nodes.append(WorkflowNode(id_val, name, platform, image, join_mode))
            
        return nodes^

    def validate_edge_references(self, nodes: List[WorkflowNode], edges: List[Hyperedge]) raises:
        """
        Validates that every hyperedge defines non-empty source and destination lists
        and references only declared node IDs.
        """
        var valid_node_ids = List[Int]()
        for i in range(len(nodes)):
            valid_node_ids.append(nodes[i].id)

        for i in range(len(edges)):
            var edge = edges[i].copy()
            if len(edge.source_ids) == 0:
                raise Error("[Parser Error] Hyperedge '" + edge.label + "' (ID " + String(edge.id) + ") has empty sources")
            if len(edge.destination_ids) == 0:
                raise Error("[Parser Error] Hyperedge '" + edge.label + "' (ID " + String(edge.id) + ") has empty destinations")
            for j in range(len(edge.source_ids)):
                var src_id = edge.source_ids[j]
                if not _contains_node_id(valid_node_ids, src_id):
                    raise Error("[Parser Error] Hyperedge '" + edge.label + "' (ID " + String(edge.id) + ") references unknown source node ID: " + String(src_id))
            for j in range(len(edge.destination_ids)):
                var dst_id = edge.destination_ids[j]
                if not _contains_node_id(valid_node_ids, dst_id):
                    raise Error("[Parser Error] Hyperedge '" + edge.label + "' (ID " + String(edge.id) + ") references unknown destination node ID: " + String(dst_id))

    def load_edges_from_yaml(mut self, yaml_path: String) raises -> List[Hyperedge]:
        """
        Parses and validates hyperedge definitions from a YAML file, cross-checking
        endpoints against declared nodes when present.
        """
        var yaml = Python.import_module("yaml")
        var builtins = Python.import_module("builtins")
        var os = Python.import_module("os")
        
        if not os.path.exists(yaml_path):
            raise Error("[Parser Error] Workflow file not found: " + yaml_path)

        print("[Parser] Loading edges from: " + yaml_path)
        
        var f = builtins.open(yaml_path, "r")
        var data = yaml.safe_load(f)
        f.close()

        if data is None or not builtins.isinstance(data, builtins.dict):
            raise Error("[Parser Error] Invalid YAML structure in file: " + yaml_path)
            
        if "edges" not in data or data["edges"] is None:
            raise Error("[Parser Error] Missing required 'edges' section in workflow file: " + yaml_path)

        var valid_node_ids = List[Int]()
        var has_nodes_section = "nodes" in data and data["nodes"] is not None and builtins.isinstance(data["nodes"], builtins.list)
        if has_nodes_section:
            var y_nodes = data["nodes"]
            for k in range(len(y_nodes)):
                var yn = y_nodes[k]
                if builtins.isinstance(yn, builtins.dict) and "id" in yn:
                    try:
                        valid_node_ids.append(atol(String(yn["id"])))
                    except:
                        raise Error("[Parser Error] Node ID must be a numeric integer, got: " + String(yn["id"]))
            
        var edges = List[Hyperedge]()
        var seen_edge_ids = List[Int]()
        var yaml_edges = data["edges"]
        if not builtins.isinstance(yaml_edges, builtins.list):
            raise Error("[Parser Error] 'edges' section must be a list in workflow file: " + yaml_path)
        
        for i in range(len(yaml_edges)):

            var y_edge = yaml_edges[i]
            var has_sources = "sources" in y_edge and y_edge["sources"] is not None
            var has_source = "source" in y_edge and y_edge["source"] is not None
            if "id" not in y_edge or "label" not in y_edge or (not has_sources and not has_source) or "destinations" not in y_edge:
                raise Error("[Parser Error] Hyperedge at index " + String(i) + " is missing required fields (id, label, source/sources, destinations)")
                
            var id_val: Int
            var source_ids = List[Int]()
            try:
                id_val = atol(String(y_edge["id"]))
                if has_sources:
                    var y_srcs = y_edge["sources"]
                    if not builtins.isinstance(y_srcs, builtins.list) or len(y_srcs) == 0:
                        raise Error("empty sources")
                    for j in range(len(y_srcs)):
                        source_ids.append(atol(String(y_srcs[j])))
                else:
                    source_ids.append(atol(String(y_edge["source"])))
            except:
                raise Error("[Parser Error] Hyperedge ID and source(s) must be numeric integers")


            for j in range(len(seen_edge_ids)):
                if seen_edge_ids[j] == id_val:
                    raise Error("[Parser Error] Duplicate Hyperedge ID found: " + String(id_val))
            seen_edge_ids.append(id_val)
            
            var label = String(y_edge["label"])
            var sync = True
            if "is_blocking" in y_edge:
                var blocking = y_edge["is_blocking"]
                if builtins.isinstance(blocking, builtins.bool):
                    sync = Bool(blocking)
                elif builtins.isinstance(blocking, builtins.int) and String(blocking) in ("0", "1"):
                    sync = String(blocking) == "1"
                else:
                    raise Error("[Parser Error] Hyperedge 'is_blocking' must be true/false or 1/0 for edge ID " + String(id_val))
            
            var is_feedback: Optional[Bool] = None
            if "is_feedback" in y_edge and y_edge["is_feedback"] is not None:
                if not builtins.isinstance(y_edge["is_feedback"], builtins.bool):
                    raise Error("[Parser Error] Hyperedge 'is_feedback' must be true or false for edge ID " + String(id_val))
                is_feedback = Bool(y_edge["is_feedback"])

            var dests = List[Int]()
            var y_dests = y_edge["destinations"]
            if y_dests is None or not builtins.isinstance(y_dests, builtins.list) or len(y_dests) == 0:
                raise Error("[Parser Error] Hyperedge '" + label + "' (ID " + String(id_val) + ") must define a non-empty list of numeric destination node IDs")
            try:
                for j in range(len(y_dests)):
                    var dest: Int = atol(String(y_dests[j]))
                    dests.append(dest)
            except:
                raise Error("[Parser Error] Hyperedge '" + label + "' (ID " + String(id_val) + ") must define a non-empty list of numeric destination node IDs")

            if has_nodes_section:
                for j in range(len(source_ids)):
                    var src_id = source_ids[j]
                    if not _contains_node_id(valid_node_ids, src_id):
                        raise Error("[Parser Error] Hyperedge '" + label + "' (ID " + String(id_val) + ") references unknown source node ID: " + String(src_id))
                for j in range(len(dests)):
                    var dst_id = dests[j]
                    if not _contains_node_id(valid_node_ids, dst_id):
                        raise Error("[Parser Error] Hyperedge '" + label + "' (ID " + String(id_val) + ") references unknown destination node ID: " + String(dst_id))
                
            print("   -> Hyperedge [" + label + "]: " + String(len(source_ids)) + " source(s) -> " + String(len(dests)) + " destination(s)")
            edges.append(Hyperedge(id_val, label, source_ids, dests, sync, is_feedback))
            
        return edges^

    def load_policy_from_yaml(mut self, yaml_path: String) raises -> String:
        """
        Loads optional placement_policy from a YAML workflow file (defaults to LATENCY_FIRST).
        """
        var yaml = Python.import_module("yaml")
        var builtins = Python.import_module("builtins")
        var os = Python.import_module("os")

        if not os.path.exists(yaml_path):
            raise Error("[Parser Error] Workflow file not found: " + yaml_path)

        var f = builtins.open(yaml_path, "r")
        var data = yaml.safe_load(f)
        f.close()

        if data is None or not builtins.isinstance(data, builtins.dict):
            raise Error("[Parser Error] Invalid YAML structure in file: " + yaml_path)

        if "placement_policy" not in data or data["placement_policy"] is None:
            return "LATENCY_FIRST"

        var policy = String(data["placement_policy"])
        if (
            policy != "LATENCY_FIRST"
            and policy != "ENERGY_AWARE"
            and policy != "CARBON_AWARE"
            and policy != "COST_AWARE"
            and policy != "BALANCED_GREEN"
        ):
            raise Error("[Parser Error] Unsupported placement_policy: " + policy)
        return policy

    def load_from_yaml(mut self, yaml_path: String) raises -> Tuple[List[WorkflowNode], List[Hyperedge]]:
        """
        Loads both nodes and hyperedges from a YAML workflow file.
        Provides a unified loading interface matching docs/USER-GUIDE.md.
        """
        var nodes = self.load_nodes_from_yaml(yaml_path)
        var edges = self.load_edges_from_yaml(yaml_path)
        self.validate_edge_references(nodes, edges)
        return (nodes^, edges^)


