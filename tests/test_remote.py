"""Remote control: Chirag's replies (cells, text, keys, holds, drags) are carried out exactly on the page."""

import asyncio
import io

import pytest
from PIL import Image

from home_agent.browser import HomeBrowser
from home_agent.remote import RemoteControl, RemoteError

from .test_secure_fill import CHROME, settings

pytestmark = pytest.mark.skipif(not CHROME, reason="no Chrome available")

PAGE = """<!doctype html><body style="margin:0;font:16px sans-serif">
<label style="position:absolute;left:220px;top:320px"><input id="box" type="checkbox"
   style="width:40px;height:40px;margin:0"> I'm not a robot</label>
<input id="code" style="position:absolute;left:20px;top:20px;width:200px">
<input id="slider" type="range" min="0" max="100" value="0"
   style="position:absolute;left:100px;top:542px;width:500px;margin:0">
<button id="hold" style="position:absolute;left:700px;top:310px;width:100px;height:80px">Press and hold</button>
<p id="out"></p>
<script>
  let t0 = 0; const b = document.getElementById('hold');
  b.addEventListener('mousedown', () => t0 = Date.now());
  b.addEventListener('mouseup', () => document.getElementById('out').innerText = 'held ' + (Date.now() - t0));
  document.getElementById('code').addEventListener('keydown', e => { if (e.key === 'Enter') document.body.dataset.sent = 1; });
</script></body>"""


def test_remote_steps(tmp_path):
    async def go():
        b = HomeBrowser(settings(tmp_path))
        await b.start()
        try:
            page = b.active_page()
            await page.set_content(PAGE)
            rc = RemoteControl(page)
            img = Image.open(io.BytesIO(await rc.shot()))
            assert img.size == (1280, 860)  # CSS pixels: cells line up with clicks
            # The checkbox is at x 220-260, y 320-360: cell C4 (200-300, 300-400), sub-spot 5 (centre, 250,350).
            assert "Clicked C4/5" in await rc.run("click C4/5")
            assert await page.is_checked("#box")
            await rc.run("click 60,30")
            await rc.run("type xk7p2")
            assert await page.input_value("#code") == "xk7p2"
            await rc.run("key enter")
            assert await page.evaluate("document.body.dataset.sent") == "1"
            await rc.run("drag B6/4 G6/6")  # slider handle at its left end -> far right
            assert int(await page.input_value("#slider")) > 80
            assert "Held H4" in await rc.run("hold H4 1.2")
            held = int((await page.inner_text("#out")).split()[1])
            assert 1000 <= held < 3000
            for bad in ["click", "click Z99", "fly away", "key f13", "drag A1"]:
                with pytest.raises(RemoteError):
                    await rc.run(bad)
        finally:
            await b.close()

    asyncio.run(go())
