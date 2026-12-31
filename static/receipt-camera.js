// Receipt images stay in a detached canvas. The caller owns the surrounding UI.
(() => {
  "use strict";

  let activeStop;
  const fallback = "请改用扫码枪。";

  function cameraError(error) {
    switch (error?.name) {
      case "NotAllowedError":
      case "SecurityError":
        return "未获相机权限，" + fallback;
      case "NotFoundError":
      case "OverconstrainedError":
        return "未找到可用摄像头，" + fallback;
      case "NotReadableError":
      case "AbortError":
        return "相机被占用或无法启动，" + fallback;
      default:
        return "无法使用相机扫码，" + fallback;
    }
  }

  function frameDecoder(zxing) {
    const readers = [new zxing.Code128Reader(), new zxing.Code39Reader()];
    const canvas = document.createElement("canvas");
    const context = canvas.getContext("2d", { willReadFrequently: true });
    if (!context) throw new Error("Canvas unavailable");

    return video => {
      const width = video.videoWidth;
      const height = video.videoHeight;
      if (!width || !height || video.readyState < 2) return;
      // Keep the full width (including quiet zones) for long codes. Only
      // sample a central horizontal band, not the entire high-res preview.
      const band = Math.min(height, Math.ceil(width / 5));
      const targetWidth = Math.min(width, 1920);
      const targetHeight = Math.round(band * targetWidth / width);
      if (canvas.width !== targetWidth) canvas.width = targetWidth;
      if (canvas.height !== targetHeight) canvas.height = targetHeight;
      context.drawImage(video, 0, Math.floor((height - band) / 2), width, band,
        0, 0, targetWidth, targetHeight);
      const source = new zxing.HTMLCanvasElementLuminanceSource(canvas);
      const bitmap = new zxing.BinaryBitmap(new zxing.GlobalHistogramBinarizer(source));
      for (const reader of readers) {
        try {
          const text = reader.decode(bitmap).getText();
          if (typeof text === "string" && /^[0-9]{21}$/.test(text)) return text;
        } catch (error) {
          if (!(error instanceof zxing.NotFoundException)) throw error;
        }
      }
    };
  }

  function open(container, onScan, onError) {
    if (activeStop) activeStop();
    let closed = false;
    let stream, video, observer, timer, deadline;
    const route = location.href;
    const dialog = container?.closest?.("dialog");

    function stop() {
      if (closed) return;
      closed = true;
      activeStop = null;
      clearTimeout(timer);
      clearTimeout(deadline);
      observer?.disconnect();
      document.removeEventListener("visibilitychange", checkPage);
      window.removeEventListener("pagehide", stop);
      window.removeEventListener("popstate", stop);
      window.removeEventListener("hashchange", stop);
      dialog?.removeEventListener("close", stop);
      if (stream) {
        for (const track of stream.getTracks()) {
          track.removeEventListener("ended", interrupted);
          track.stop();
        }
        stream = null;
      }
      if (video) {
        video.removeEventListener("error", interrupted);
        video.srcObject = null;
        video.remove();
        video = null;
      }
    }

    function checkPage() {
      if (closed) return false;
      if (document.hidden || location.href !== route || !container?.isConnected ||
          container.closest("[hidden]") || (dialog && !dialog.open) ||
          (video && !container.contains(video))) {
        stop();
        return false;
      }
      return true;
    }

    function fail(message) {
      if (closed) return;
      stop();
      onError(message);
    }

    function interrupted() {
      fail("相机已中断，" + fallback);
    }

    async function start() {
      if (!checkPage()) return;
      if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia) {
        fail("当前浏览器无法调用相机，" + fallback);
        return;
      }
      document.addEventListener("visibilitychange", checkPage);
      window.addEventListener("pagehide", stop);
      window.addEventListener("popstate", stop);
      window.addEventListener("hashchange", stop);
      dialog?.addEventListener("close", stop);
      observer = new MutationObserver(checkPage);
      observer.observe(document.documentElement, {
        childList: true, subtree: true, attributeFilter: ["hidden", "open"]
      });
      deadline = setTimeout(() => fail("相机启动超时，" + fallback), 30000);

      const zxing = await import(`./vendor/receipt-zxing-2.3.8.js?v=${document.documentElement.dataset.clientRelease || "1"}`);
      if (!checkPage()) return;
      const decode = frameDecoder(zxing);
      const acquired = await navigator.mediaDevices.getUserMedia({
        audio: false,
        video: { facingMode: { ideal: "environment" }, width: { ideal: 1920 }, height: { ideal: 1080 } }
      });
      // The permission prompt cannot be aborted. Its late result belongs
      // only to this invocation, even if a new scanner has already opened.
      if (!checkPage()) {
        acquired.getTracks().forEach(track => track.stop());
        return;
      }
      stream = acquired;
      const track = stream.getVideoTracks()[0];
      if (!track || track.readyState === "ended") return interrupted();
      track.addEventListener("ended", interrupted);
      video = document.createElement("video");
      video.className = "receipt-camera-video";
      video.muted = true;
      video.playsInline = true;
      video.setAttribute("aria-label", "小票条码取景");
      video.addEventListener("error", interrupted);
      container.appendChild(video);
      video.srcObject = stream;
      await video.play();
      if (!checkPage()) return;
      clearTimeout(deadline);
      deadline = setTimeout(() => fail("未识别到小票，请重试或使用扫码枪。"), 90000);

      function scan() {
        if (!checkPage()) return;
        let text;
        try {
          text = decode(video);
        } catch {
          fail("相机识别失败，" + fallback);
          return;
        }
        if (text) {
          stop();
          onScan(text);
          return;
        }
        timer = setTimeout(scan, 130);
      }
      timer = setTimeout(scan, 0);
    }

    activeStop = stop;
    // Even an unsupported device receives the teardown before any callback.
    Promise.resolve().then(start).catch(error => fail(cameraError(error)));
    return stop;
  }

  window.ReceiptCamera = { open };
})();
