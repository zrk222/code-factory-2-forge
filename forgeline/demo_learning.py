"""forge demo-learning — show why repeated notes alone cannot change policy."""
from __future__ import annotations
import tempfile, time
from pathlib import Path
from .learning import LearningKernel
from .skill_memory import record_lesson, lessons_for

C = {"g":"\033[92m","c":"\033[96m","y":"\033[93m","d":"\033[2m","b":"\033[1m","x":"\033[0m"}
def p(m): print(m); time.sleep(0.02)

def run():
    root = Path(tempfile.mkdtemp()); (root/"skills").mkdir()
    k = LearningKernel(root, promote_threshold=3)
    p(f"\n{C['b']}✦ ForgeLine — recursive learning loop{C['x']}")
    p(f"{C['d']}  A promotion needs three verified failure-and-repair pairs.{C['x']}\n")

    p(f"{C['c']}[1] observe{C['x']} — a test obligation is reported in three examples")
    for i in range(3):
        record_lesson(root, phase="fill", failure_code="A_TEST", fix="A_TEST missing assertion", feature=f"run{i}")
        p(f"      {C['y']}▲{C['x']} example {i+1}: A_TEST recorded")

    p(f"\n{C['c']}[2] verify{C['x']} — check for repaired failures")
    promoted = k.promote(lessons_for(root, "fill"))
    p(f"      Promoted: {promoted}. These notes remain advisory until verified repairs exist.")

if __name__ == "__main__":
    run()
