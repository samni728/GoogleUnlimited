"use strict";
// Six-step read-only navigation extracted from the GT user journey.
// This file deliberately contains no caption writer, cloud RPC, upload POST or deletion.
(function (root) {
  const steps = [
    ["选择来源", "选择照片来源"],
    ["扫描预览", "扫描与预览"],
    ["相册画质", "相册与画质"],
    ["重复核对", "重复项核对"],
    ["文件确认", "文件审核与放行"],
    ["上传进度", "查看上传进度"]
  ];
  const number = x => Math.max(0, Number(x) || 0);
  const basename = path => String(path||"").split("/").filter(Boolean).pop() || "未命名来源";
  function stages(source,status={}) {
    if (!source) return steps.map(([short,name],i)=>({short,name,done:false,
      state:i===0?"请先添加或选择来源":"等待来源",
      detail:i===0?"请先添加新来源或选择已有来源":"选择照片来源后即可查看当前步骤。"}));
    const all=number(source.indexed_files);
    const accepted=number(source.api_accepted);
    const dup=number(source.duplicate);
    const pending=number(source.pending_review_count);
    const queued=number(source.queued_count);
    const failed=number(source.failed_count)+number(source.interrupted_count);
    const scanning=!!source.scanning;
    const finished=all>0&&!scanning&&!source.uploading&&!pending&&!queued&&!failed&&accepted+dup>=all;
    return [
      {short:steps[0][0],name:steps[0][1],done:true,state:"已选择",
       detail:"当前来源："+basename(source.path)},
      {short:steps[1][0],name:steps[1][1],done:all>0&&!scanning,
       state:scanning?"扫描中":all?"已索引 "+all+" 项":"待扫描",
       detail:"扫描只建立本地索引，不等于允许上传。"},
      {short:steps[2][0],name:steps[2][1],done:!!source.album_confirmed,
       state:source.album_confirmed?"相册已确认":"待确认相册",
       detail:"目标相册与原画质设置需由用户亲自核对。"},
      {short:steps[3][0],name:steps[3][1],done:all>0&&pending===0,
       state:pending?"待确认 "+pending+" 项":all?"没有待确认文件":"等待扫描",
       detail:"检查重复候选及文件内容；通用工作台不自动提交选择。"},
      {short:steps[4][0],name:steps[4][1],done:all>0&&pending===0&&(queued>0||accepted>0||dup>0),
       state:pending?"尚待人工确认":queued?"已排队 "+queued+" 项":
         accepted||dup?"已进入处理记录":"等待确认",
       detail:"文件确认和来源上传许可仍由原有按钮独立控制。"},
      {short:steps[5][0],name:steps[5][1],done:finished,
       state:finished?"本地处理已结束":source.uploading||status.upload_enabled?"查看实时进度":"尚未开始 / 暂停",
       detail:"已接收 API "+accepted+" 项，已去重 "+dup+" 项，排队 "+queued+
         " 项。API 已接收不等于云端逐项核验。"}
    ];
  }
  const model={steps,stages};
  if(typeof module!=="undefined" && module.exports)module.exports=model;
  if(typeof document==="undefined")return;
  const $=id=>document.getElementById(id);
  const view={status:null,sourceId:""};
  const el=(tag,cls,txt)=>{const e=document.createElement(tag);if(cls)e.className=cls;if(txt!==undefined)e.textContent=String(txt);return e;};
  const activeSources=()=>Array.isArray(view.status?.sources)?
    view.status.sources.filter(s=>s.ui_visibility==="visible"&&!s.archived):[];
  function chosenSource(){return activeSources().find(s=>String(s.id)===view.sourceId)||null;}
  function gotoStage(index){
    const src=chosenSource();
    const focus=node=>{
      if(!node)return;
      if(node.tagName==="DETAILS")node.open=true;
      node.scrollIntoView({behavior:window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches?"auto":"smooth",block:"center"});
      if(node.matches("button,input,select,a"))node.focus({preventScroll:true});
    };
    if(index===0||!src){focus($("add-btn"));return;}
    if(index===5){focus($("upload-monitor"));return;}
    if(index===3){focus($("sources"));const row=findRow(src);
      focus(row?.querySelector(".source-review-details")||row||$("sources"));return;}
    if(index===4){focus(findRow(src)?.querySelector(".source-review-details")||findRow(src)||$("sources"));return;}
    if(index===2){focus(findRow(src)?.querySelector(".source-album-settings")||findRow(src)||$("sources"));return;}
    focus(findRow(src)||$("sources"));
  }
  function findRow(source){
    return [...document.querySelectorAll("#sources-list .source-entry")].find(row=>
      row.querySelector(".source-meta strong")?.title===source.path);
  }
  function render(){
    const selector=$("gu-source-flow-select"),selected=view.sourceId;
    selector.replaceChildren(el("option",null,"请先添加新来源或选择已有来源"));
    selector.firstChild.value="";
    activeSources().forEach(s=>{const o=el("option",null,basename(s.path));o.value=String(s.id);selector.append(o);});
    if(activeSources().some(s=>String(s.id)===selected))selector.value=selected;
    else {view.sourceId="";selector.value="";}
    const stagesData=stages(chosenSource(),view.status||{});
    const root=$("gu-source-flow-stages");root.replaceChildren();
    stagesData.forEach((step,i)=>{
      const b=el("button","gu-flow-card"+(step.done?" is-complete":""));
      b.type="button";b.setAttribute("aria-label",`${i+1} ${step.name}：${step.state}`);
      b.onclick=()=>gotoStage(i);
      const top=el("span","gu-flow-heading");top.append(el("span","gu-flow-index",step.done?"✓":String(i+1)),el("strong",null,step.short));
      b.append(top,el("span","gu-flow-state",step.state),el("small",null,step.detail));
      root.append(b);
    });
    const done=stagesData.filter(s=>s.done).length;
    $("gu-source-flow-progress").textContent=view.sourceId?done+" / 6 个阶段已就绪":"请先选择来源";
  }
  async function update(){
    try{
      const response=await fetch("/api/status",{credentials:"same-origin",cache:"no-store"});
      if(!response.ok)throw new Error("HTTP "+response.status);
      view.status=await response.json(); render();
      $("gu-source-flow-warning").hidden=true;
    } catch(error) {$("gu-source-flow-warning").hidden=false;
      $("gu-source-flow-warning").textContent="无法读取最新来源状态："+error.message;}
  }
  document.addEventListener("DOMContentLoaded",()=>{
    if(!$("gu-source-flow-stages"))return;
    $("gu-source-flow-select").addEventListener("change",event=>{view.sourceId=event.target.value;render();});
    $("gu-source-flow-refresh").addEventListener("click",update);
    $("gu-source-flow-add").addEventListener("click",()=>gotoStage(0));
    update();setInterval(()=>{if(!document.hidden)update();},12000);
  });
})(typeof window!=="undefined"?window:undefined);
