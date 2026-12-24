import { useRef, useState } from 'react'
import type { ApiClient } from '../api/client'
import { ApiError } from '../api/client'
import type { ManagedSkill } from '../api/management'
import type { DirtyGuard } from '../state/navigation'
import { Card, FieldList } from './management/components'
import { LeaveGuardDialog, useDirtyLeaveGuard } from './management/LeaveGuard'
import { buttonClass, fieldClass } from './management/styles'
import type { Mutate } from './management/types'
import { commandId } from './lib/editor'

type Validation={scripts?:string[];requested_permissions?:string[];dependencies?:string[];valid:boolean;tree_digest?:string;skill_id?:string;conflicts:string[];errors:string[];file_count:number;total_bytes:number}
function useSkillAction(client:ApiClient,onChanged:()=>void){
  const retry=useRef<{key:string;id:string}|null>(null);const [message,setMessage]=useState('');const [busy,setBusy]=useState(false)
  const run=async<T,>(body:Record<string,unknown>):Promise<T|null>=>{if(busy)return null;setBusy(true);const key=JSON.stringify(body);const id=retry.current?.key===key?retry.current.id:commandId('skill');retry.current={key,id};try{const result=await client.skillAction<T>({...body,command_id:id});retry.current=null;setMessage(body.action==='validate'?'校验完成，请检查来源、权限和脚本。':'操作已保存。');return result}catch(e){const rejected=e instanceof ApiError&&e.status>=400&&e.status<500;if(rejected)retry.current=null;else onChanged();setMessage(rejected?(e as Error).message:'操作结果未确认；正在重新读取，可重试相同操作。');return null}finally{setBusy(false)}}
  return {run,message,busy}
}
export function SkillRemoval({client,scope,item,version,digest,onChanged}:{client:ApiClient;scope:string;item:ManagedSkill;version:string;digest:string;onChanged:()=>void}){
  const [remove,setRemove]=useState<'binding'|'version'|null>(null);const {run,message,busy}=useSkillAction(client,onChanged)
  const source=item.versions.find(v=>v.version.version_id===version)?.version.source_kind??item.status.source_kind
  const target=scope==='global'?'全局安装':'本项目绑定'
  return <div className="space-y-2"><div className="flex gap-2"><button type="button" className={buttonClass} onClick={()=>setRemove('binding')}>移除此{scope==='global'?'全局':'项目'}绑定</button><button type="button" className={buttonClass} disabled={!version||!['imported','generated'].includes(source)} onClick={()=>setRemove('version')}>移除所选包版本</button></div>
    {remove&&<Card title="确认移除 Skill"><p className="text-sm">{target} · {item.status.name} · {source}</p><p className="text-sm">{remove==='version'?'将删除此不可变包版本并移除绑定。仍被运行或历史引用的版本不能删除。':'移除当前范围的选择与启用绑定；包版本保留。'}</p><button type="button" className={buttonClass} disabled={busy} onClick={()=>void run({action:'remove',scope,skill_id:item.status.skill_id,source,version_id:remove==='version'?version:null,expected_binding_digest:digest,confirmed:true}).then(v=>{if(v){setRemove(null);onChanged()}})}>确认移除</button><button type="button" className={buttonClass} onClick={()=>setRemove(null)}>返回</button></Card>}
    {message&&<p role="status">{message}</p>}</div>
}
export function SkillOperations({client,scope,onChanged,onClose,registerGuard}:{client:ApiClient;scope:string;mutate:Mutate;onChanged:()=>void;onClose?:()=>void;registerGuard?:(guard:DirtyGuard)=>()=>void}){
  const [path,setPath]=useState('');const [source,setSource]=useState<'imported'>('imported');const [preview,setPreview]=useState<Validation|null>(null)
  const {run,message,busy}=useSkillAction(client,onChanged)
  const dirty=path.trim().length>0||preview!==null
  const {open:guardOpen,settle}=useDirtyLeaveGuard(registerGuard,dirty)
  const target=scope==='global'?'全局（所有项目均可选用，但默认不在本项目自动启用）':'本项目（仅影响当前项目，安装后默认停用）'
  const cancel=()=>{setPath('');setPreview(null);onClose?.()}
  return <div className="space-y-4"><Card title="安装本地 Skill（独立步骤）">
    <p className="text-xs text-secondary">步骤：1. 选择来源与目录 → 2. 预览校验（未安装） → 3. 确认安装范围。安装后保持未启用状态。</p>
    <label className="block text-sm">来源<select aria-label="Skill 来源" className={fieldClass} value={source} onChange={e=>setSource(e.target.value as 'imported')}><option value="imported">本地目录（SKILL.md）</option></select></label>
    <label className="block text-sm">包含 SKILL.md 的目录<input aria-label="Skill 本地目录" className={fieldClass} value={path} onChange={e=>{setPath(e.target.value);setPreview(null)}} placeholder="/absolute/path/to/skill"/></label>
    <p className="text-xs text-secondary">确认范围：{target}</p>
    <div className="flex flex-wrap gap-2">
      <button type="button" className={buttonClass} disabled={busy||!path.startsWith('/')} onClick={()=>void run<Validation>({action:'validate',scope,path,source}).then(setPreview)}>校验目录与预览</button>
      {(onClose||dirty)&&<button type="button" className={buttonClass} disabled={busy} onClick={cancel}>取消</button>}
    </div>
    {preview&&<div className="space-y-2 rounded border border-subtle p-3">
      <p className="text-xs text-secondary" role="status">仅完成预览校验，尚未安装；确认范围后才会写入包内容（新安装默认停用，重装保留原绑定）。</p>
      <FieldList items={[
        {label:'预览结果',value:preview.valid?'校验通过':'校验未通过'},
        {label:'安装范围',value:scope==='global'?'全局（影响所有项目可选列表）':'仅当前项目'},
        {label:'脚本',value:preview.scripts?.join('、') || '无'},
        {label:'申请权限',value:preview.requested_permissions?.join('、') || '无'},
        {label:'依赖',value:preview.dependencies?.join('、') || '无'},
        {label:'文件数',value:String(preview.file_count ?? 0)},
        {label:'冲突',value:(preview.conflicts ?? []).join('；')||'无'},
        {label:'错误',value:(preview.errors ?? []).join('；')||'无'},
      ]}/>
      {preview.conflicts?.includes('identity_conflict') && <p role="alert">同一技能标识已有不同内容。普通安装不能覆盖已有版本，请使用独立标识。</p>}
      <div className="flex flex-wrap gap-2">
        <button type="button" className={buttonClass} disabled={busy||!preview.valid||(preview.conflicts?.length ?? 0)>0} onClick={()=>void run({action:'install',scope,path,source,expected_tree_digest:preview.tree_digest,confirmed:true}).then(v=>{if(v){setPreview(null);setPath('');onChanged()}})}>确认安装此版本</button>
        <button type="button" className={buttonClass} disabled={busy} onClick={cancel}>取消安装</button>
      </div>
    </div>}
    {message&&<p role="status">{message}</p>}
    <LeaveGuardDialog open={guardOpen} title="Skill 安装草稿尚未完成" description="离开将丢失未提交的安装配置。" onDiscard={()=>{setPath('');setPreview(null);settle(true);onClose?.()}} onStay={()=>settle(false)}/>
    </Card>
  </div>
}
