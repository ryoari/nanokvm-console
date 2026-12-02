"""Browser checks for the external (desktop-stream) picture source.

Synthetic DOM, peers and WHEP answers only. No target input or device connection.
"""
from test_console_state_races import page  # noqa: F401  (shared fixture)

SETUP = r'''async(answer)=>{
  window.whep=[];
  window.fetch=async(url,opts)=>{whep.push({url,method:opts.method,body:opts.body});
    return answer.ok?{ok:true,text:async()=>'v=0 answer'}:{ok:false,text:async()=>JSON.stringify({detail:answer.detail,retryable:answer.retryable})}};
  Peer.prototype.iceGatheringState='complete';
  Peer.prototype.addEventListener=function(){};Peer.prototype.removeEventListener=function(){};
  await w.open();await w.current.ws.receive({type:'ready',video:'external'});
}'''

PLAY = r'''async()=>{
  const c=document.createElement('canvas');c.width=640;c.height=360;
  window.track=c.captureStream(20).getVideoTracks()[0];w.current.pc.ontrack({track});
  window.paint=setInterval(()=>{const g=c.getContext('2d');g.fillStyle='#'+Math.floor(Math.random()*0xffffff).toString(16).padStart(6,'0');g.fillRect(0,0,640,360)},40);
  w.current.pc.connectionState='connected';w.current.pc.onconnectionstatechange();await w.video.play();
}'''


def test_external_offer_goes_to_local_relay_not_device(page):
    page.evaluate(SETUP, {'ok': True})
    assert page.evaluate("whep.length===1 && whep[0].url==='/api/console/whep' && whep[0].method==='POST'")
    assert page.evaluate("w.current.ws.sent.every(v=>v.type!=='signal')")
    assert page.evaluate("w.current.pc.remoteDescription.sdp==='v=0 answer'")


def test_input_waits_for_fresh_frames(page):
    page.evaluate(SETUP, {'ok': True})
    assert page.locator('#consoleArm').is_disabled()
    page.evaluate(PLAY)
    page.wait_for_function('w.videoReady()')
    assert not page.locator('#consoleArm').is_disabled()


def test_frozen_picture_disarms_and_does_not_rearm(page):
    page.evaluate(SETUP, {'ok': True})
    page.evaluate(PLAY)
    page.wait_for_function('w.videoReady()')
    page.evaluate("async()=>{document.getElementById('consoleArm').click();await w.current.ws.receive({type:'input-status',accepted:true,armed:true})}")
    assert page.evaluate('w.current.armed')
    # Freeze: stop drawing and end the canvas track so no new frames are presented.
    page.evaluate('clearInterval(paint);track.stop()')
    page.wait_for_function('!w.current.armed && !w.current.fresh', timeout=4000)
    assert page.evaluate("w.current.ws.sent.some(v=>v.value?.op==='disarm')")
    assert page.locator('#consoleArm').is_disabled()
    assert 'stopped updating' in page.locator('#consoleMessage').inner_text()


def test_refused_login_is_shown_and_not_retried(page):
    page.evaluate(SETUP, {'ok': False, 'detail': 'Desktop stream refused the saved viewer login.', 'retryable': False})
    page.wait_for_function('!w.current')
    page.wait_for_timeout(1100)
    assert 'viewer login' in page.locator('#consoleMessage').inner_text()
    assert page.evaluate('sockets.length===1 && !w.retryTimer')


def test_unreachable_stream_is_retried_without_arming(page):
    page.evaluate("()=>{const native=setTimeout;window.setTimeout=(fn,ms,...a)=>native(fn,ms===1000?20:ms,...a)}")
    page.evaluate(SETUP, {'ok': False, 'detail': 'Desktop stream unreachable. Check that it is running.', 'retryable': True})
    page.wait_for_function('sockets.length===2')
    assert page.evaluate("sockets.every(s=>s.sent.every(v=>v.value?.op!=='arm'))")
