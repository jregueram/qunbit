/* Each Android installation evaluates one signed paper proposal at a time. */
(function(root){
  function create({api, bridge, session, clock=Date.now, randomId=()=>crypto.randomUUID(), notify=()=>{}}){
    let state="",ready=false, device="", deviceName="", pending=null, publicPending=null, after=0, working=false, lastBridge=null, revision=0;
    function report(text){
      const label=device ? "Equipo "+device.slice(-6)+(deviceName?" ("+deviceName+")":"")+" · "+text : text;
      if(state!==label){state=label;notify(label);}
    }
    const painted=new Set();
    const sending=new Set();
    function reset(){
      painted.clear();sending.clear();
      state="";ready=false;device="";deviceName="";pending=null;publicPending=null;after=0;lastBridge=null;revision++;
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
      if(publicPending && detail.id===publicPending.request){
        if(detail.status!=="answer" && detail.status!=="error")return;
        if(detail.status==="answer" && /^(UP|FLAT|DOWN)$/.test(detail.text))publicPending.direction=detail.text;
        else publicPending=null;
        after=0;void tick();return;
      }
      if(!pending || detail.id!==pending.request)return;
      if(detail.status!=="error" && detail.status!=="answer")return;
      const vote=String(detail.text||"").trim();
      if(detail.status==="error"){
        pending.observation="error";
        if(pending.diagnostics && /^(context_limit|input_limit|runner_timeout|runner_failure|invalid_output|device_busy|model_missing|unsupported|local_io)$/.test(vote))pending.errorCode=vote;
      }
      else if(vote==="ABSTAIN")pending.observation="abstained";
      else if(vote!=="PASS" && vote!=="WAIT")pending.observation="error";
      else pending.vote=vote;
      if(Number.isSafeInteger(detail.inference_ms) && detail.inference_ms>0 && detail.inference_ms<=180000)
        pending.inferenceMs=detail.inference_ms;
      after=0;void tick();
    }
    async function tick(){
      const owner=session(), local=bridge(), now=clock();
      if(!owner || !local?.peer || working || now<after)return;
      const inBackground=()=>local.background?.("status")==="on";
      const optedIn=()=>local.general?.("status")==="on";
      const generalOnly=inBackground();
      if(publicPending && (publicPending.owner!==owner || !optedIn() || now>=publicPending.expires*1000))publicPending=null;
      // Updated native services poll both public and paper work while the screen sleeps.
      if(generalOnly && !pending && !publicPending && (!optedIn() || typeof local.publicDirection==="function"))return;
      if(local!==lastBridge){lastBridge=local;local.status();return;}
      if(!ready || !device){after=now+60000;local.status();return;}
      if(pending && (pending.owner!==owner || now>(pending.expires+210)*1000))pending=null;
      if(pending && !pending.vote && !pending.observation)return;
      working=true;
      const generation=revision;
      const valid=()=>revision===generation && owner===session();
      after=now+10000;
      try{
        if(pending){
          const sent=pending;
          const observed=sent.observation || (now>=sent.expires*1000?"late":null);
          const body=observed ? {action:"peer_observation",status:observed} : {action:"peer_vote",opinion:sent.vote};
          const result=await api("qwen",{...body,device_id:device,task_id:sent.id,token:sent.token,
            ...(sent.errorCode && observed==="error" ? {error_code:sent.errorCode} : {}),
            ...(sent.inferenceMs ? {inference_ms:sent.inferenceMs} : {})});
          if(valid() && pending===sent && result.accepted){
            if(observed)report({abstained:"El modelo se abstuvo.",late:"La revisión llegó fuera de plazo.",error:"Error en la revisión local."}[observed]);
            else report(sent.vote==="PASS"?"Voto recibido por el HP: seguir con la evaluación.":"Voto recibido por el HP: esperar.");
            pending=null;
          }
          return;
        }
        if(publicPending?.direction){
          const sent=publicPending;
          const receipt=await api("qwen",{action:"general_result",device_id:device,task_id:sent.id,
            token:sent.token,result:{direction:sent.direction}});
          if(valid() && publicPending===sent && receipt.accepted){
            publicPending=null;report("Pronóstico público recibido por el HP.");
          }
          return;
        }
        if(publicPending && generalOnly)return;
        const capacity=local.capacity?.();
        async function claim(body){
          if(!capacity || capacity.protocol!==1)return api("qwen",body);
          try{return await api("qwen",{...body,capacity});}
          catch(error){if(error?.status!==400)throw error;return api("qwen",body);}
        }
        const identity={device_id:device,...(deviceName?{device_name:deviceName}:{})};
        let assignment;
        if(generalOnly){
          // The native service owns paper review; the visible panel can take a public job.
          // Older servers reject this action. Their native paper worker continues independently.
          assignment=await claim({action:"general_task",device_id:device});
        }else{
          try{
            assignment=await claim({action:optedIn() && !publicPending?"peer_task_general":"peer_task",...identity});
          }catch(error){
            if(!optedIn() || inBackground() || ![400,404].includes(error?.status))throw error;
            assignment=await claim({action:"peer_task",...identity});
          }
        }
        const {task,general}=assignment;
        if(valid() && !task && general && optedIn() && !publicPending){
          if(!/^[0-9a-f]{32}$/.test(general.id) || !/^[0-9a-f]{64}$/.test(general.token) ||
             !Number.isFinite(general.expires) || clock()>=general.expires*1000)return;
          if(general.kind==="public_direction_5m_v1"){
            if(!local.publicDirection || !capacity?.context_tokens ||
               !general.payload || Object.keys(general.payload).length!==1 ||
               typeof general.payload.prompt!=="string" || general.payload.prompt.length>5000)return;
            const request="public-"+randomId();
            publicPending={owner,request,id:general.id,token:general.token,expires:general.expires};
            local.publicDirection(JSON.stringify({id:request,context:general.payload.prompt,expires:general.expires}));
            return;
          }
          const values=general.payload?.returns_bp;
          if(general.kind!=="public_return_summary_v1" || !Array.isArray(values) ||
             values.length<1 || values.length>32 ||
             !values.every(v=>Number.isSafeInteger(v) && Math.abs(v)<=10000))return;
          const result={count:values.length,minimum_bp:Math.min(...values),maximum_bp:Math.max(...values),
                        sum_bp:values.reduce((a,b)=>a+b,0),positive:values.filter(v=>v>0).length};
          const receipt=await api("qwen",{action:"general_result",device_id:device,task_id:general.id,
                                         token:general.token,result});
          if(valid() && receipt.accepted)report("Resumen de retornos públicos verificado por el HP.");
          return;
        }
        if(!valid() || generalOnly || inBackground() || !task || !task.id || typeof task.prompt!=="string" || task.prompt.length>5000 ||
           typeof task.token!=="string" || !task.token || !Number.isFinite(task.expires) || clock()>=task.expires*1000)return;
        const request="peer-"+randomId();
        pending={owner,request,id:task.id,expires:task.expires,token:task.token,diagnostics:task.diagnostics_version===1,vote:null};
        report("Evaluando una propuesta con el modelo local.");
        local.peer(JSON.stringify({id:request,context:task.prompt}));
      }catch(e){
        if(valid() && e?.status>=400 && e.status<500 && e.status!==429){
          if(publicPending?.direction)publicPending=null;
          else pending=null;
        }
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
