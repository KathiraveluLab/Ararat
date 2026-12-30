from std import sys
from std.python import Python
from src.controller.sdn import AraratOrchestrator
from src.core.loop_goal import LoopProgress
from src.infra.parser import WorkflowParser


def main() raises:
    """
    `load <file>...` prints why each workflow is rejected. `rounds <until> <max rounds> <output>...`
    prints what a loop does after each output.
    """
    var args = sys.argv()
    if args[1] == "load":
        for i in range(2, len(args)):
            var parser = WorkflowParser()
            var orchestrator = AraratOrchestrator()
            try:
                var graph = parser.load_from_yaml(args[i])
                orchestrator.initialize_workflow(graph[0], graph[1])
                print("RESULT accepted")
            except error:
                print("RESULT", String(error))
        return
    var progress = LoopProgress()
    for i in range(4, len(args)):
        progress.finish_round(args[2], atol(args[3]), args[i])
        print("RESULT", progress.describe("L"))
