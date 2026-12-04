/* Each Android installation evaluates one signed paper proposal at a time. */
(function(root){
  function create({api, bridge, session, clock=Date.now, randomId=()=>crypto.randomUUID(), notify=()=>{}}){
    let state="",ready=false, device="", deviceName="", pending=null, after=0, working=false, lastBridge=null, revision=0;
    function report(text){
      const label=device ? "Equipo "+device.slice(-6)+(deviceName?" ("+deviceName+")":"")+" · "+text : text;
      if(state!==label){state=label;notify(label);}
    }
    const painted=new Set();
    const sending=new Set();
    function reset(){
      painted.clear();sending.clear();
      state="";ready=false;device="";deviceName="";pending=null;after=0;lastBridge=null;revision++;
    }
    function onLocal(detail){
      if(!detail)return;
      if(!detail.id){
        ready=detail.status==="ready";
        if(typeof detail.deviceId==="string" && /^[A-Za-z0-9_-]{1,80}$/.test(detail.deviceId))
          device=detail.deviceId;
        if(typeof detail.deviceName==="string")deviceName=detail.deviceName.trim().slice(0,100);
        if(ready && device && !pending)report("Disponible para el comité paper.");
        return;
      }
      if(!pending || detail.id!==pending.request)return;
      if(detail.status==="error"){report("El modelo no pudo completar esta revisión.");pending=null;after=clock()+10000;return;}
      if(detail.status!=="answer")return;
      const vote=String(detail.text||"").trim();
      if(vote!=="PASS" && vote!=="WAIT"){report("Se abstuvo en esta propuesta.");pending=null;after=clock()+15000;return;}
      pending.vote=vote;after=0;void tick();
    }
    async function tick(){
      const owner=session(), local=bridge(), now=clock();
      if(!owner || !local?.peer || working || now<after)return;
      if(local!==lastBridge){lastBridge=local;local.status();return;}
      if(!ready || !device){after=now+60000;local.status();return;}
      if(pending && (pending.owner!==owner || now>=pending.expires*1000))pending=null;
      if(pending && !pending.vote)return;
      working=true;
      const generation=revision;
      const valid=()=>revision===generation && owner===session();
      after=now+10000;
      try{
        if(pending){
          const sent=pending;
          const result=await api("qwen",{action:"peer_vote",device_id:device,task_id:sent.id,token:sent.token,opinion:sent.vote});
          if(valid() && pending===sent && result.accepted){report(sent.vote==="PASS"?"Voto recibido por el HP: seguir con la evaluación.":"Voto recibido por el HP: esperar.");pending=null;}
          return;
        }
        const {task}=await api("qwen",{action:"peer_task",device_id:device,...(deviceName?{device_name:deviceName}:{})});
        if(!valid() || !task || !task.id || typeof task.prompt!=="string" || task.prompt.length>5000 ||
           typeof task.token!=="string" || !task.token || !Number.isFinite(task.expires) || clock()>=task.expires*1000)return;
        const request="peer-"+randomId();
        pending={owner,request,id:task.id,expires:task.expires,token:task.token,vote:null};
        report("Evaluando una propuesta con el modelo local.");
        local.peer(JSON.stringify({id:request,context:task.prompt}));
      }catch(e){
        if(valid() && e?.status>=400 && e.status<500 && e.status!==429)pending=null;
      }finally{working=false;}
    }
    async function acknowledge(receipt){
      const epoch=revision;
      if(!session() || !device || !ready || painted.has(receipt) || sending.has(receipt))return;
      sending.add(receipt);
      try{
        const result=await api("qwen",{action:"peer_render",device_id:device,receipt_id:receipt});
        if(epoch===revision && result.accepted)painted.add(receipt);
      }catch{ /* The next visible wallet refresh retries. */ }
      finally{sending.delete(receipt);}
    }
    return {tick,onLocal,reset,acknowledge,status:()=>state};
  }
  if(typeof module!=="undefined" && module.exports)module.exports=create;
  else root.createQunbitPeer=create;
})(globalThis);
