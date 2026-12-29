"""Reproduce the supplied Q37 topology. No inferred ports, evidence or device aliases."""
import sys
from pathlib import Path

A, AP, AG, C1, C2, F1, F2, GW, ISP, END = (
    "EMPLOYEE_WIFI_CLIENT02", "HQ_HR_AP01", "AGG_SW_03", "CORE_SW_01", "CORE_SW_02",
    "FW_01", "FW_02", "BJHQ_CSR1000V_GW_01", "CHINAUNICOM_SW", "GOOGLEWEBSERVER01")
pairs = [(C1,C2), (C1,F1), (C1,F2), (ISP,GW), (C1,AG), (ISP,END), (GW,F1),
         (GW,F2), (C2,AG), (C2,F1), (C2,F2), (AG,AP), (AP,A)]
overview = dict(scope="case_authorized",
                nodes=[dict(id=n, type="device") for n in sorted({n for p in pairs for n in p})],
                edges=[dict(id=f"e{i}", source=s, target=t,
                            relation="attachment_toward" if i in (6,13) else "physical_link")
                       for i,(s,t) in enumerate(pairs,1)])

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from anthill.context.scoping_adjacency import render_yaml, scoping_adjacency

    print(render_yaml(scoping_adjacency(overview, source=A)), end="")
