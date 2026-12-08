const test = require('node:test');
const assert = require('node:assert/strict');
const {steps, stages} = require('../webui/source-workflow.js');
const source={id:7,path:'/fake/Family',indexed_files:15,api_accepted:3,duplicate:2,
  pending_review_count:4,queued_count:6,failed_count:0,interrupted_count:0,
  uploading:false,album_confirmed:true,enabled:true,upload_ready:true,scanning:false};
test('six stages are generic, without caption or private cloud writer',()=>{
  assert.equal(steps.length,6);
  assert.deepEqual(steps.map(x=>x[0]),['选择来源','扫描预览','相册画质','重复核对','文件确认','上传进度']);
  assert.equal(steps.join(' ').includes('说明'),false);
});
test('fresh workspace never auto-selects a source and stays neutral',()=>{
  const result=stages(null,{});
  assert.equal(result.length,6);
  assert.equal(result.every(s=>s.done===false),true);
  assert.match(result[0].detail,/请先添加新来源或选择已有来源/);
});
test('upload in progress is not mistaken for complete',()=>{
  const result=stages(source,{upload_enabled:true});
  assert.deepEqual(result.map(s=>s.done),[true,true,true,false,false,false]);
  assert.match(result[5].detail,/API 已接收不等于云端逐项核验/);
});
test('server reporting API accepted must not imply cloud verified',()=>{
  const finished={...source,indexed_files:12,api_accepted:10,duplicate:2,
    pending_review_count:0,queued_count:0,uploading:false};
  const result=stages(finished,{});
  assert.equal(result[5].done,true);
  assert.equal(result[5].state,'本地处理已结束');
  assert.match(result[5].detail,/不等于云端逐项核验/);
});
test('offline / no media / failed does not show final success',()=>{
  const result=stages({...source,scanning:true,failed_count:1},{});
  assert.equal(result[1].done,false);
  assert.equal(result[5].done,false);
  const empty=stages({...source,indexed_files:0,api_accepted:0,duplicate:0,pending_review_count:0,queued_count:0},{});
  assert.equal(empty[1].done,false);
  assert.equal(empty[3].done,false);
  assert.equal(empty[5].done,false);
});
