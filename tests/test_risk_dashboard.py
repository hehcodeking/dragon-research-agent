"""Execute the offline workbench script in a memory-only DOM, without a browser."""
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

from dragon_agent.backtest import replay
from dragon_agent.dashboard import write_dashboard
from dragon_agent.demo import demo_snapshots
from dragon_agent.strategy import analyze

_NODE = Path.home() / ".cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin/node"
NODE = shutil.which("node") or (str(_NODE) if _NODE.is_file() else None)


def render(report, result):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        html = write_dashboard(root / "index.html", report, result).read_text()
        payload = re.search(r'<script id="payload" type="application/json">(.*?)</script>', html, re.S).group(1)
        script = re.search(r'<script>(.*?)</script>', html, re.S).group(1)
        prefix = """
const elements = new Map();
function element(id) {
  if (!elements.has(id)) elements.set(id, {textContent:'', innerHTML:'', style:{},
    value:id==='filter'?'all':id==='sort'?'score':'',
    addEventListener:()=>{}, classList:{add:()=>{},remove:()=>{}},
    insertAdjacentHTML:function(where,content){this.innerHTML=content+this.innerHTML;}});
  return elements.get(id);
}
global.document={getElementById:element,querySelectorAll:()=>[],addEventListener:()=>{}};
element('payload').textContent=__DATA__;
""".replace("__DATA__", json.dumps(payload))
        suffix = """
console.log(JSON.stringify({risk:element('risk-params').innerHTML,
  replay:element('replay-body').innerHTML,rows:element('rows').innerHTML,
  notice:element('notice').textContent}));
"""
        js = root / "script.js"
        js.write_text(prefix + script + suffix, encoding="utf-8")
        output = subprocess.run([NODE, str(js)], check=True, text=True, capture_output=True, timeout=10)
    return json.loads(output.stdout)


@unittest.skipUnless(NODE, "Node.js required to execute workbench script")
class RiskDashboardTests(unittest.TestCase):
    def test_default_risk_and_realized_metrics_render_without_script_error(self):
        frames = demo_snapshots()
        report = analyze(frames[-1], now=frames[-1]["available_at"], historical=True)
        view = render(report, replay(frames))
        self.assertIn("单股假设亏损预算", view["risk"])
        self.assertIn("0.5%", view["risk"])
        self.assertIn("3.0%", view["risk"])
        self.assertIn("已平仓交易", view["replay"])
        self.assertIn("双边费用已计入", view["replay"])
        self.assertIn("合成演示数据", view["notice"])

    def test_absent_replay_keeps_explicit_empty_state(self):
        sample = demo_snapshots()[-1]
        report = analyze(sample, now=sample["available_at"], historical=True)
        self.assertIn("本报告未运行回放", render(report, None)["replay"])


if __name__ == "__main__":
    unittest.main()
