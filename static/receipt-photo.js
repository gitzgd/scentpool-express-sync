/* One shutter press per receipt. No gallery storage, EXIF, microphone or continuous upload. */
async function jpeg(source) {
  const width=source.videoWidth||source.naturalWidth, height=source.videoHeight||source.naturalHeight;
  if(!width||!height) throw Error("相机尚未对焦，请重拍。");
  const canvas=document.createElement("canvas");
  try {
    for(const edge of [1920,1640,1380,1080]){
      const ratio=Math.min(1,edge/Math.max(width,height));
      canvas.width=Math.round(width*ratio);
      canvas.height=Math.round(height*ratio);
      canvas.getContext("2d").drawImage(source,0,0,canvas.width,canvas.height);
      for(const q of [.9,.81,.7]){
        const shot=await new Promise(resolve=>canvas.toBlob(resolve,"image/jpeg",q));
        if(shot?.size && shot.size<=270*1024) return shot;
      }
    }
    throw Error("请靠近单据号重拍，减少背景。");
  } finally { canvas.width=canvas.height=0; }
}

export async function photoFile(file) {
  if(!file||file.size>22*1024*1024) throw Error("请选择 22 MB 以内的照片。");
  const url=URL.createObjectURL(file);
  try {
    const image=new Image();
    image.src=url;
    await image.decode();
    if(image.naturalWidth*image.naturalHeight>53000000)throw Error();
    return await jpeg(image);
  } catch {throw Error("无法打开这张照片，请重拍或选择 JPG。");}
  finally {URL.revokeObjectURL(url);}
}

export function camera(form,onPhoto,onClose) {
  const dialog=document.createElement("dialog");
  dialog.className="receipt-lens";
  dialog.setAttribute("aria-label","拍照识别单据号");
  dialog.innerHTML=`<header><strong>拍小票</strong><button type="button" aria-label="关闭拍照">关闭</button></header>
    <div class="lens-preview"><video playsinline autoplay muted></video><div class="lens-guide"></div></div>
    <div class="lens-tip" role="status">正在打开后置摄像头…</div>
    <button type="button" class="lens-shot" disabled>拍照并查单</button>
    <small>仅拍单据号区域 · 照片用于本次识别，不留存</small>`;
  document.body.append(dialog);
  const video=dialog.querySelector("video"), shot=dialog.querySelector(".lens-shot");
  let closed=false,stream;
  const page=location.href;
  const observer=new MutationObserver(()=>{if(!form.isConnected||location.href!==page) finish();});
  const hide=()=>{if(document.hidden)finish();};
  const stop=()=>finish();
  const timer=setTimeout(()=>finish(null,"相机启动超时，请用相册或手输入单。"),17000);
  function finish(data=null,error=""){
    if(closed)return;
    closed=true;
    clearTimeout(timer);
    observer.disconnect();
    stream?.getTracks().forEach(t=>t.stop());
    video.srcObject=null;
    document.removeEventListener("visibilitychange",hide);
    window.removeEventListener("pagehide",stop);
    window.removeEventListener("popstate",stop);
    if(dialog.open)dialog.close();
    dialog.remove();
    if(data)onPhoto(data);else onClose(error);
  }
  dialog.querySelector("header button").onclick=stop;
  dialog.oncancel=stop;
  dialog.onclose=stop;
  shot.onclick=async()=>{
    shot.disabled=true;
    try{finish(await jpeg(video));}catch(e){finish(null,e.message);}
  };
  observer.observe(document.body,{childList:true,subtree:true});
  document.addEventListener("visibilitychange",hide);
  window.addEventListener("pagehide",stop);
  window.addEventListener("popstate",stop);
  (async()=>{
    try {
      dialog.showModal();
      stream=await navigator.mediaDevices.getUserMedia({audio:false,video:{
        facingMode:{ideal:"environment"},width:{ideal:1920},height:{ideal:1080}
      }});
      if(closed){stream.getTracks().forEach(t=>t.stop());return;}
      video.muted=true;video.playsInline=true;video.srcObject=stream;
      await video.play();
      if(closed)return;
      clearTimeout(timer);
      dialog.querySelector(".lens-tip").textContent="对准「单据号」一整行，保持清晰";
      shot.disabled=false;
    } catch(e) {
      finish(null,e.name==="NotAllowedError"?"请允许使用相机，或从相册选择小票。":"无法打开摄像头，请改用相册或输入单号。");
    }
  })();
  return stop;
}
