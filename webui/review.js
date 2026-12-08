"use strict";
// Read-only visual comparison. Local keeper picks never call a mutation API.
const $ = id => document.getElementById(id);
const selections = new Map();
let page = 0, groups = [], total = 0;
const pageSize = 20;
function node(tag, cls, txt) {
  const x = document.createElement(tag);
  if (cls) x.className = cls;
  if (txt !== undefined) x.textContent = String(txt);
  return x;
}
function fmt(n) { const v=Number(n)||0; return v >= 1048576 ? (v/1048576).toFixed(1)+" MB" : Math.ceil(v/1024)+" KB"; }
async function data(url) {
  const r = await fetch(url,{credentials:"same-origin",cache:"no-store"});
  if(!r.ok) throw new Error("本地服务无法读取审核分组（HTTP "+r.status+"）");
  return r.json();
}
function thumbnailUrl(id) { return "/api/duplicate-review/thumbnail?job_id="+encodeURIComponent(id); }
function openPreview(id, name) {
  const dlg=$("lightbox"),img=$("large");
  img.src=thumbnailUrl(id); img.alt="预览："+name;
  if(typeof dlg.showModal==="function") dlg.showModal();
}
function updateSummary() {
  $("group-count").textContent=total;
  $("selected-count").textContent=selections.size;
  $("file-count").textContent=groups.reduce((a,g)=>a+(Number(g.n)||0),0);
  $("page").textContent=total?`${page*pageSize+1}–${Math.min(total,(page+1)*pageSize)} / ${total}`:"没有重复组";
  $("prev").disabled=page===0; $("next").disabled=(page+1)*pageSize>=total;
}
function matchesFilter(group) {
  const mode=$("filter").value;
  return mode==="all" || (mode==="chosen")===selections.has(group.digest);
}
async function members(group, holder) {
  holder.replaceChildren(node("p","muted","正在加载照片缩略图…"));
  try {
    const result=await data("/api/duplicate-review/members?digest="+encodeURIComponent(group.digest)+"&limit=100");
    const grid=node("div","photo-grid");
    result.members.forEach(item=>{
      const cell=node("article","photo-card");
      const image=node("button","image-button"); image.type="button";
      if(item.media_kind==="image") {
        const img=node("img","thumb");img.loading="lazy";img.alt="预览 "+item.name;
        img.src=thumbnailUrl(item.id);img.addEventListener("error",()=>{img.replaceWith(node("span","no-preview","格式不可预览"));});
        image.append(img); image.title="放大查看";image.onclick=()=>openPreview(item.id,item.name);
      } else { image.append(node("span","no-preview","视频 / 无缩略图"));image.disabled=true; }
      const info=node("div","item-copy");info.append(node("strong",null,item.name),node("small",null,item.path),
          node("small",null,`来源 ${item.source_id} · ${item.album_name||"未命名相册"} · ${fmt(item.bytes)}`));
      const choose=node("button","pick",selections.get(group.digest)===item.id?"✓ 拟保留":"拟保留此文件");
      choose.type="button"; choose.setAttribute("aria-pressed",String(selections.get(group.digest)===item.id));
      choose.onclick=()=>{
        if(selections.get(group.digest)===item.id)selections.delete(group.digest);
        else selections.set(group.digest,item.id);
        grid.querySelectorAll(".pick").forEach(button=>{
          const active=button===choose&&selections.get(group.digest)===item.id;
          button.classList.toggle("selected",active);
          button.textContent=active?"✓ 拟保留":"拟保留此文件";
          button.setAttribute("aria-pressed",String(active));
        });
        updateSummary();
      };
      if(selections.get(group.digest)===item.id)choose.classList.add("selected");
      cell.append(image,info,choose);grid.append(cell);
    });
    holder.replaceChildren(grid);
    if(result.total>result.members.length)holder.append(node("p","muted","此组较大，仅显示前100项；不会自动选择或处理剩余文件。"));
  } catch(e){holder.replaceChildren(node("p","error",e.message));}
}
function render() {
  const root=$("groups");root.replaceChildren();
  const visible=groups.filter(matchesFilter);
  if(!visible.length)root.append(node("p","empty","此页没有符合条件的分组。"));
  visible.forEach((g,i)=>{
    const box=node("details","group");
    const summary=node("summary","group-title");
    summary.append(node("strong",null,"重复组 "+(page*pageSize+i+1)),node("span","meta",`${g.n} 份相同内容 · ${g.source_count} 个来源 · 单份 ${fmt(g.bytes)}`));
    if(selections.has(g.digest))summary.append(node("span","state","本页已拟选代表"));
    const holder=node("div","members");
    box.append(summary,holder);box.addEventListener("toggle",()=>{if(box.open)members(g,holder);});
    root.append(box);
  });updateSummary();
}
async function load(next=page) {
  $("message").textContent="正在读取本地重复分组…";
  try {
    const result=await data("/api/duplicate-review/groups?limit="+pageSize+"&offset="+(next*pageSize));
    page=next;groups=result.groups;total=result.total;
    $("message").textContent=total?"请展开任意一组，查看本地缩略图并进行视觉对照。":"目前没有待审核的重复分组。";
    render();
  } catch(e){$("message").textContent=e.message;}
}
$("reload").onclick=()=>load(0);
$("prev").onclick=()=>load(Math.max(0,page-1));
$("next").onclick=()=>load(page+1);
$("filter").onchange=render;
$("close").onclick=()=>$("lightbox").close();
$("lightbox").onclick=event=>{if(event.target===$("lightbox"))$("lightbox").close();};
load(0);
