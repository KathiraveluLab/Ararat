from std.python import Python, PythonObject


def wait_for_database(driver: PythonObject, limit_ms: Int) raises:
    """
    Returns once Neo4j answers, at once if it already does. Raises the last connection error
    if it stays away for longer than limit_ms.
    """
    var clock = Python.import_module("time")
    var limit = Float64(limit_ms) / 1000
    var started = Float64(py=clock.monotonic())
    var pause = 0.1
    var waiting = False
    while True:
        try:
            driver.verify_connectivity()
            if waiting:
                print("   [Control Plane] Neo4j is reachable again.")
            return
        except error:
            var waited = Float64(py=clock.monotonic()) - started
            if waited + pause > limit:
                raise Error("Neo4j did not come back within " + String(limit_ms) + " ms: " + String(error))
            if not waiting:
                print("   [Control Plane] No connection to Neo4j, waiting up to " + String(limit_ms) + " ms for it: " + String(error))
                waiting = True
        clock.sleep(pause)
        pause = min(pause * 2, 2.0)
