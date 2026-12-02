//! Minimal WHEP (RFC 9725) signaling client for an external picture source,
//! such as MediaMTX on the target computer. Only SDP signaling passes through
//! here; WebRTC media flows directly to the browser. The URL comes from the
//! private profile, never from the browser, and session URLs must stay on the
//! configured origin.
use crate::{Result, profile::ExternalVideo};
use base64::{Engine, engine::general_purpose::STANDARD};
use http_body_util::{BodyExt, Full};
use std::time::Duration;
use tokio::{net::TcpStream, time::timeout};

const MAX_SDP: usize = 65536;

pub struct Answer {
    pub sdp: String,
    pub resource: Option<String>,
}

async fn request(
    target: &url::Url,
    method: &str,
    auth: &str,
    body: Option<&str>,
) -> Result<(u16, Option<String>, Vec<u8>)> {
    let host = target.host_str().ok_or("Missing external video host.")?;
    let host = host.trim_start_matches('[').trim_end_matches(']');
    let port = target.port_or_known_default().ok_or("Missing external video port.")?;
    let tcp = timeout(Duration::from_secs(3), TcpStream::connect((host, port)))
        .await
        .map_err(|_| "Desktop stream unreachable. Check that it is running.")?
        .map_err(|_| "Desktop stream unreachable. Check that it is running.")?;
    let (mut sender, connection) =
        hyper::client::conn::http1::handshake(hyper_util::rt::TokioIo::new(tcp))
            .await
            .map_err(|_| "Desktop stream request failed.")?;
    let task = tokio::spawn(async move {
        let _ = connection.await;
    });
    let result = timeout(Duration::from_secs(8), async {
        let mut path = target.path().to_owned();
        if let Some(q) = target.query() {
            path.push('?');
            path.push_str(q);
        }
        let mut builder = hyper::Request::builder()
            .method(method)
            .uri(path)
            .header("Host", &target[url::Position::BeforeHost..url::Position::AfterPort])
            .header("Authorization", auth);
        if body.is_some() {
            builder = builder.header("Content-Type", "application/sdp");
        }
        let request = builder
            .body(Full::new(bytes::Bytes::from(body.unwrap_or("").to_owned())))
            .map_err(|_| "Invalid desktop stream request.")?;
        let mut response = sender
            .send_request(request)
            .await
            .map_err(|_| "Desktop stream request failed.")?;
        let status = response.status().as_u16();
        let location = response
            .headers()
            .get("location")
            .and_then(|v| v.to_str().ok())
            .map(str::to_owned);
        let mut bytes = Vec::new();
        while let Some(frame) = response.body_mut().frame().await {
            let frame = frame.map_err(|_| "Desktop stream response failed.")?;
            if let Ok(data) = frame.into_data() {
                if bytes.len() + data.len() > MAX_SDP {
                    return Err("Desktop stream response too large.");
                }
                bytes.extend_from_slice(&data);
            }
        }
        Ok((status, location, bytes))
    })
    .await
    .map_err(|_| "Desktop stream request timed out.");
    task.abort();
    result?
}

fn auth(v: &ExternalVideo) -> String {
    format!("Basic {}", STANDARD.encode(format!("{}:{}", v.username, v.password)))
}

/// Resolve a WHEP session URL and keep it on the configured origin.
fn resource(base: &url::Url, location: &str) -> Option<String> {
    let u = base.join(location).ok()?;
    (u.origin() == base.origin() && u.username().is_empty() && u.password().is_none())
        .then(|| u.to_string())
}

pub async fn offer(v: &ExternalVideo, sdp: &str) -> Result<Answer> {
    let base = v.validate()?;
    if sdp.is_empty() || sdp.len() > MAX_SDP || !sdp.starts_with("v=0") {
        return Err("Invalid video offer.");
    }
    let (status, location, body) = request(&base, "POST", &auth(v), Some(sdp)).await?;
    match status {
        200 | 201 => {}
        401 | 403 => return Err("Desktop stream refused the saved viewer login."),
        404 => return Err("Desktop stream path not found. Check that the screen capture is running."),
        _ => return Err("Desktop stream declined the video offer."),
    }
    let sdp = String::from_utf8(body).map_err(|_| "Invalid desktop stream answer.")?;
    if !sdp.starts_with("v=0") {
        return Err("Invalid desktop stream answer.");
    }
    Ok(Answer {
        sdp,
        resource: location.and_then(|l| resource(&base, &l)),
    })
}

pub async fn delete(v: &ExternalVideo, resource_url: &str) {
    let (Ok(base), Ok(target)) = (v.validate(), url::Url::parse(resource_url)) else {
        return;
    };
    if target.origin() != base.origin() {
        return;
    }
    let _ = request(&target, "DELETE", &auth(v), None).await;
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn session_urls_stay_on_configured_origin() {
        let base = url::Url::parse("http://desktop:8889/screen/whep").unwrap();
        assert_eq!(
            resource(&base, "/screen/whep/abc").as_deref(),
            Some("http://desktop:8889/screen/whep/abc")
        );
        assert!(resource(&base, "http://other:8889/x").is_none());
        assert!(resource(&base, "http://desktop:9999/x").is_none());
        assert!(resource(&base, "http://u:p@desktop:8889/x").is_none());
    }
}
