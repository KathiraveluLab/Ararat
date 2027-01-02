from std.collections import List


struct PolicyWeights(Copyable, Movable):
    """
    How much each objective counts when a host is chosen, see score_node_with_policy.
    The defaults of the policies must stay consistent with POLICY_WEIGHTS in scripts/placement.py.
    """
    var lambda_w: Float64  # latency
    var mu_w: Float64      # bandwidth
    var eta_w: Float64     # energy
    var carbon_w: Float64  # carbon
    var kappa_w: Float64   # cost

    def __init__(
        out self, lambda_w: Float64 = 0.5, mu_w: Float64 = 0.01, eta_w: Float64 = 0.0, carbon_w: Float64 = 0.0,
        kappa_w: Float64 = 0.0,
    ):
        self.lambda_w = lambda_w
        self.mu_w = mu_w
        self.eta_w = eta_w
        self.carbon_w = carbon_w
        self.kappa_w = kappa_w

    @staticmethod
    def of(policy: String) -> PolicyWeights:
        """The weights a named policy has unless others are asked for. An unknown name counts as LATENCY_FIRST."""
        if policy == "ENERGY_AWARE":
            return PolicyWeights(eta_w=3.0)
        if policy == "CARBON_AWARE":
            return PolicyWeights(carbon_w=10.0)
        if policy == "COST_AWARE":
            return PolicyWeights(kappa_w=350.0)
        if policy == "BALANCED_GREEN":
            return PolicyWeights(eta_w=2.5, carbon_w=5.0, kappa_w=120.0)
        return PolicyWeights()
