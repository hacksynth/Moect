import {useCallback,useEffect,useMemo,useRef,useState,type MouseEvent} from 'react'
import {CalendarClock,ChevronDown,FolderSearch,History,Pencil,Play,Plus,Trash2,X} from 'lucide-react'
import {Badge} from '@/components/ui/badge'
import {Button} from '@/components/ui/button'
import {Dialog,DialogContent,DialogDescription,DialogTitle,useDialogTriggerShape} from '@/components/ui/dialog'
import {Input} from '@/components/ui/input'
import {Loader} from '@/components/ui/loader'
import {Switch} from '@/components/ui/switch'
import {toast} from '@/components/ui/toast'
import type {CreateScheduledExportForm,ScheduledArchive,ScheduledArchivePick,ScheduledExport,ScheduledExportHistory,ScheduledExportsResponse,ScheduleType} from '@/types/api'
import {call} from './native'

const types:[ScheduleType,string][]=[['daily','每天'],['weekly','每周'],['monthly','每月'],['custom','自定义 Cron']]
const weekdays=['日','一','二','三','四','五','六']
const statusNames={success:'成功',failed:'失败',partial:'部分完成',skipped:'已跳过'} as const
const triggerNames={schedule:'按时',catch_up:'补跑',manual:'手动'} as const
const statusClass:Record<string,string>={
  success:'text-green-700 bg-green-50 dark:text-green-300 dark:bg-green-950/40',
  failed:'text-red-700 bg-red-50 dark:text-red-300 dark:bg-red-950/40',
  partial:'text-amber-700 bg-amber-50 dark:text-amber-300 dark:bg-amber-950/40',
  skipped:'text-zinc-700 bg-zinc-100 dark:text-zinc-300 dark:bg-zinc-800',
}
const when=(value?:string)=>value?new Date(value).toLocaleString('zh-CN',{month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit',weekday:'short'}):'—'
const seconds=(ms:number)=>ms<60000?`${Math.max(1,Math.round(ms/1000))} 秒`:`${Math.round(ms/60000)} 分钟`

type Draft={id?:string;name:string;scheduleType:ScheduleType;executeTime:string;dayOfWeek:number;dayOfMonth:number;cronExpression:string;
  direction:'after'|'both';refreshSnapshot:boolean;enabled:boolean;archives:(ScheduledArchive&{token?:string})[]}
const emptyDraft=():Draft=>({name:'',scheduleType:'daily',executeTime:'03:00',dayOfWeek:1,dayOfMonth:1,cronExpression:'0 3 * * *',
  direction:'after',refreshSnapshot:true,enabled:true,archives:[]})

function StatusBadge({status}:{status:keyof typeof statusNames}){
  return <Badge className={'text-[11px] px-1.5 py-0 rounded-full border-0 '+statusClass[status]}>{statusNames[status]}</Badge>
}

type Props={tasks:any[];connected:boolean;onOpenTasks:()=>void}

export function ScheduledExportsPage({tasks,connected,onOpenTasks}:Props){
  const [data,setData]=useState<ScheduledExportsResponse|null>(null),[error,setError]=useState('')
  const [draft,setDraft]=useState<Draft|null>(null),[editorOpen,setEditorOpen]=useState(false),[saving,setSaving]=useState(false)
  const [picking,setPicking]=useState(false),[formError,setFormError]=useState(''),[next,setNext]=useState<{nextRun:string;following:string}|null>(null)
  const [removing,setRemoving]=useState<ScheduledExport|null>(null),[busy,setBusy]=useState('')
  const [expanded,setExpanded]=useState<string|null>(null)
  const [editorShape,recordEditorShape]=useDialogTriggerShape(),[removeShape,recordRemoveShape]=useDialogTriggerShape()
  const alive=useRef(true)
  const load=useCallback(async()=>{
    try{const result=await call('scheduled_list');if(alive.current){setData(result);setError('')}}
    catch(e){if(alive.current)setError((e as Error).message)}
  },[])
  useEffect(()=>{alive.current=true;void load();return()=>{alive.current=false}},[load])
  useEffect(()=>{
    const timer=window.setInterval(()=>void load(),data?.running?1500:5000)
    return()=>window.clearInterval(timer)
  },[load,data?.running])
  // Live preview of the next two due times while editing.
  useEffect(()=>{
    if(!draft||!editorOpen)return
    let current=true
    const timer=window.setTimeout(()=>{
      call('scheduled_next',timing(draft)).then(result=>{if(current){setNext(result);setFormError('')}})
        .catch(e=>{if(current){setNext(null);setFormError((e as Error).message)}})
    },250)
    return()=>{current=false;window.clearTimeout(timer)}
  },[draft?.scheduleType,draft?.executeTime,draft?.dayOfWeek,draft?.dayOfMonth,draft?.cronExpression,editorOpen])
  const eligible=useMemo(()=>{
    const seen=new Set<string>()
    return tasks.filter(t=>t.kind==='export'&&t.status==='completed'&&t.incremental===true).filter(t=>{
      const key=t.title;if(seen.has(key))return false;seen.add(key);return true
    }).slice(0,30)
  },[tasks])
  const [fromTasks,setFromTasks]=useState(false)

  function timing(d:Draft){
    return d.scheduleType==='custom'?{scheduleType:d.scheduleType,cronExpression:d.cronExpression}
      :{scheduleType:d.scheduleType,executeTime:d.executeTime,dayOfWeek:d.dayOfWeek,dayOfMonth:d.dayOfMonth}
  }
  const openEditor=(event:MouseEvent<HTMLElement>,item?:ScheduledExport)=>{
    recordEditorShape(event);setFormError('');setNext(null);setFromTasks(false)
    setDraft(item?{id:item.id,name:item.name,scheduleType:item.scheduleType,executeTime:item.executeTime||'03:00',dayOfWeek:item.dayOfWeek??1,
      dayOfMonth:item.dayOfMonth??1,cronExpression:item.cronExpression||'0 3 * * *',direction:item.direction,refreshSnapshot:item.refreshSnapshot,
      enabled:item.enabled,archives:item.archives.map(a=>({...a}))}:emptyDraft())
    setEditorOpen(true)
  }
  const addPick=(pick:ScheduledArchivePick)=>setDraft(d=>{
    if(!d)return d
    const archives=d.archives.filter(a=>a.path!==pick.path)
    return {...d,name:d.name||pick.name,archives:[...archives,{id:pick.token,token:pick.token,name:pick.name,path:pick.path,batch:pick.batch}]}
  })
  const pickFolder=async()=>{
    setPicking(true);setFormError('')
    try{const pick=await call('choose_scheduled_archive');if(!pick.cancelled)addPick(pick)}
    catch(e){setFormError((e as Error).message)}finally{setPicking(false)}
  }
  const pickTask=async(id:string)=>{
    setPicking(true);setFormError('');setFromTasks(false)
    try{addPick(await call('scheduled_task_archive',{id}))}catch(e){setFormError((e as Error).message)}finally{setPicking(false)}
  }
  const save=async()=>{
    if(!draft)return
    setSaving(true);setFormError('')
    const form:CreateScheduledExportForm={id:draft.id,name:draft.name,...timing(draft),direction:draft.direction,refreshSnapshot:draft.refreshSnapshot,
      enabled:draft.enabled,archives:draft.archives.map(a=>a.token?{token:a.token}:{id:a.id})}
    try{setData(await call('scheduled_save',form));setEditorOpen(false);toast.success(draft.id?'定时任务已更新':'定时任务已创建')}
    catch(e){setFormError((e as Error).message)}finally{setSaving(false)}
  }
  const act=async(key:string,action:string,payload:any,success?:string)=>{
    setBusy(key)
    try{const result=await call(action,payload);if(result?.scheduledExports)setData(result);else void load();if(success)toast.success(success)}
    catch(e){toast.error('操作未完成',{description:(e as Error).message})}finally{setBusy('')}
  }
  const remove=async()=>{if(removing){await act('delete-'+removing.id,'scheduled_delete',{id:removing.id},'已删除定时任务');setRemoving(null)}}

  if(!data)return <div className="p-5">{error?<p role="alert" className="text-sm text-red-600">{error}</p>:<div className="flex justify-center py-16"><Loader size={20}/></div>}</div>
  const names=Object.fromEntries(data.scheduledExports.map(s=>[s.id,s.name]))
  return <div className="p-5 space-y-6">
    <div className="flex items-start justify-between gap-4 flex-wrap">
      <div className="space-y-1 max-w-xl">
        <h2 className="text-[15px] font-semibold flex items-center gap-2"><CalendarClock className="w-4 h-4"/>定时增量更新</h2>
        <p className="text-[13px] text-muted-foreground leading-relaxed">Moect 运行期间，按设定时间刷新微信快照，再为所选 HTML 归档追加新消息。时间以本机为准；软件关闭时错过的更新，会在下次打开后补跑一次。</p>
      </div>
      <Button size="sm" className="rounded-full" disabled={!data.canCreate} title={data.canCreate?undefined:'请先连接微信账号'} onClick={event=>openEditor(event)}>
        <Plus className="w-3.5 h-3.5 mr-1.5"/>新建定时任务
      </Button>
    </div>
    {!connected&&<p className="rounded-xl bg-amber-500/10 px-4 py-3 text-[13px] text-amber-800 dark:text-amber-200">尚未连接微信。定时任务会在连接原账号后才执行。</p>}
    {data.running&&<div role="status" className="flex items-center gap-3 rounded-xl bg-primary/10 px-4 py-3 text-[13px]">
      <Loader size={14}/><span className="font-medium">{data.running.name}</span><span className="text-muted-foreground">{data.running.stage}</span>
      <Button size="sm" variant="ghost" className="ml-auto h-7 rounded-full text-xs" onClick={onOpenTasks}>查看任务进度</Button>
    </div>}
    {data.scheduledExports.length?<div className="space-y-2">
      {data.scheduledExports.map(item=><div key={item.id} className="rounded-xl bg-black/[0.025] dark:bg-white/[0.035] px-4 py-3.5">
        <div className="flex items-start gap-3">
          <Switch checked={item.enabled} aria-label={(item.enabled?'停用 ':'启用 ')+item.name} disabled={busy==='toggle-'+item.id}
            onCheckedChange={enabled=>void act('toggle-'+item.id,'scheduled_toggle',{id:item.id,enabled})} className="mt-0.5"/>
          <div className="min-w-0 flex-1 space-y-1">
            <div className="flex items-center gap-2 min-w-0">
              <span className="truncate text-sm font-medium">{item.name}</span>
              {item.lastStatus&&<StatusBadge status={item.lastStatus}/>}
            </div>
            <div className="flex flex-wrap gap-x-4 gap-y-0.5 text-xs text-muted-foreground">
              <span>{item.description}</span>
              <span>{item.direction==='both'?'补齐两端':'追加新消息'}</span>
              <span>{item.refreshSnapshot?'先刷新快照':'使用当前快照'}</span>
              <span>下次 {item.enabled?when(item.nextRun):'已停用'}</span>
              {item.lastRun&&<span>上次 {when(item.lastRun)}</span>}
            </div>
            <ul className="flex flex-wrap gap-1.5 pt-1">{item.archives.map(a=><li key={a.id} title={a.path}
              className="max-w-[260px] truncate rounded-full bg-background/70 px-2 py-0.5 text-[11px] text-foreground/80 dark:bg-white/10">{a.name}</li>)}</ul>
            {!item.accountMatches&&<p className="text-xs text-amber-700 dark:text-amber-300">当前连接的不是创建时的微信账号{item.accountName?`（${item.accountName}）`:''}，到时会跳过。</p>}
          </div>
          <div className="flex items-center gap-1 shrink-0">
            <Button size="sm" variant="ghost" className="h-8 w-8 rounded-full p-0" title="立即运行" aria-label={'立即运行 '+item.name}
              disabled={!!data.running||busy==='run-'+item.id} onClick={()=>void act('run-'+item.id,'scheduled_run',{id:item.id},'已开始运行，可在任务页查看进度')}><Play className="w-4 h-4"/></Button>
            <Button size="sm" variant="ghost" className="h-8 w-8 rounded-full p-0" title="编辑" aria-label={'编辑 '+item.name} onClick={event=>openEditor(event,item)}><Pencil className="w-4 h-4"/></Button>
            <Button size="sm" variant="ghost" className="h-8 w-8 rounded-full p-0 text-muted-foreground/60 hover:text-red-500" title="删除" aria-label={'删除 '+item.name}
              disabled={data.running?.id===item.id} onClick={event=>{recordRemoveShape(event);setRemoving(item)}}><Trash2 className="w-4 h-4"/></Button>
          </div>
        </div>
      </div>)}
    </div>:<div className="flex flex-col items-center justify-center py-14 text-center">
      <CalendarClock className="w-8 h-8 text-muted-foreground/20 mb-3"/>
      <p className="text-[13px] font-medium">还没有定时任务</p>
      <p className="mt-1 max-w-sm text-xs text-muted-foreground leading-relaxed">先用 HTML 格式导出会话（不压缩、不按关键词或类型筛选），再在这里选择该归档文件夹。批量归档请选择总目录。</p>
    </div>}
    <section className="space-y-2">
      <div className="flex items-center justify-between">
        <h3 className="text-sm font-medium flex items-center gap-2"><History className="w-4 h-4"/>运行记录</h3>
        {!!data.history.length&&<Button size="sm" variant="ghost" className="h-7 rounded-full text-xs" disabled={busy==='clear'}
          onClick={()=>void act('clear','scheduled_clear_history',{},'运行记录已清空')}>清空记录</Button>}
      </div>
      {data.history.length?<ul className="divide-y divide-black/[0.04] dark:divide-white/[0.05]">
        {data.history.map((h:ScheduledExportHistory)=><li key={h.id} className="py-2.5 text-[13px]">
          <button type="button" className="flex w-full items-center gap-2 text-left" aria-expanded={expanded===h.id}
            disabled={!h.archives.length} onClick={()=>setExpanded(expanded===h.id?null:h.id)}>
            {!!h.archives.length&&<ChevronDown className={'size-3.5 shrink-0 text-muted-foreground transition-transform '+(expanded===h.id?'':'-rotate-90')}/>}
            <span className="tabular-nums text-muted-foreground">{when(h.executedAt)}</span>
            <span className="truncate font-medium">{names[h.scheduledExportId]||h.scheduleName}</span>
            <StatusBadge status={h.status}/>
            <span className="text-xs text-muted-foreground">{triggerNames[h.trigger]}{h.snapshotRefreshed?' · 已刷新快照':''}</span>
            <span className="ml-auto shrink-0 text-xs tabular-nums text-muted-foreground">新增 {h.messageCount.toLocaleString()} 条 · {seconds(h.duration)}</span>
          </button>
          {h.error&&<p className="mt-1 pl-5 text-xs text-red-600 dark:text-red-400 break-words">{h.error}</p>}
          {expanded===h.id&&<ul className="mt-1.5 space-y-1 pl-5 text-xs">{h.archives.map(a=><li key={a.id} className="flex gap-2">
            <span className={a.status==='failed'?'text-red-600 dark:text-red-400':'text-muted-foreground'}>{a.status==='failed'?'失败':'完成'}</span>
            <span className="truncate font-medium">{a.name}</span>
            <span className="truncate text-muted-foreground">{a.detail}</span>
          </li>)}</ul>}
        </li>)}
      </ul>:<p className="py-6 text-center text-xs text-muted-foreground">暂无运行记录</p>}
    </section>

    <Dialog open={editorOpen} onOpenChange={open=>{if(!open&&!saving)setEditorOpen(false)}}>
      <DialogContent frosted triggerShape={editorShape} className="max-w-lg w-[calc(100%_-_2rem)] max-h-[calc(100vh_-_2rem)]" scrollAreaClassName="p-6 space-y-4">
        <div>
          <DialogTitle>{draft?.id?'编辑定时任务':'新建定时任务'}</DialogTitle>
          <DialogDescription className="mt-2 leading-relaxed text-foreground/80">到点后刷新快照，再沿用各归档上次的导出设置补充消息。</DialogDescription>
        </div>
        {draft&&<div className="space-y-4 text-[13px]">
          <label className="block space-y-1.5"><span className="font-medium">名称</span>
            <Input value={draft.name} maxLength={60} placeholder="默认使用第一份归档的名称" onChange={e=>setDraft({...draft,name:e.target.value})}/></label>
          <div className="space-y-1.5">
            <span className="font-medium">频率</span>
            <div role="group" aria-label="频率" className="grid grid-cols-4 gap-1 rounded-2xl bg-black/[0.04] p-1 dark:bg-white/[0.06]">
              {types.map(([value,label])=><button key={value} type="button" aria-pressed={draft.scheduleType===value}
                className="rounded-xl px-1 py-1.5 text-[13px] text-foreground/80 hover:text-foreground aria-pressed:bg-background aria-pressed:text-foreground aria-pressed:shadow-sm dark:aria-pressed:bg-white/15"
                onClick={()=>setDraft({...draft,scheduleType:value})}>{label}</button>)}
            </div>
          </div>
          {draft.scheduleType==='custom'?<label className="block space-y-1.5"><span className="font-medium">Cron 表达式</span>
            <Input value={draft.cronExpression} spellCheck={false} className="font-mono" placeholder="0 3 * * *" onChange={e=>setDraft({...draft,cronExpression:e.target.value})}/>
            <span className="block text-xs text-muted-foreground">5 段：分 时 日 月 周，支持 * , - /。例如 <code>0 */6 * * *</code> 每 6 小时，<code>30 2 * * 1-5</code> 工作日 2:30。</span>
          </label>:<div className="flex flex-wrap items-end gap-3">
            <label className="space-y-1.5"><span className="block font-medium">时间</span>
              <Input type="time" required value={draft.executeTime} className="w-32" onChange={e=>setDraft({...draft,executeTime:e.target.value})}/></label>
            {draft.scheduleType==='monthly'&&<label className="space-y-1.5"><span className="block font-medium">每月第几日</span>
              <Input type="number" min={1} max={31} value={draft.dayOfMonth} className="w-24" onChange={e=>setDraft({...draft,dayOfMonth:Number(e.target.value)||1})}/></label>}
          </div>}
          {draft.scheduleType==='weekly'&&<div role="group" aria-label="每周执行日" className="flex gap-1">
            {weekdays.map((label,index)=><button key={label} type="button" aria-pressed={draft.dayOfWeek===index}
              className="size-8 rounded-full text-[13px] bg-black/[0.04] dark:bg-white/[0.06] aria-pressed:bg-primary aria-pressed:text-primary-foreground"
              onClick={()=>setDraft({...draft,dayOfWeek:index})}>{label}</button>)}
          </div>}
          {draft.scheduleType==='monthly'&&draft.dayOfMonth>28&&<p className="text-xs text-muted-foreground">没有这一天的月份，会在当月最后一天执行。</p>}
          {next&&<p className="text-xs text-muted-foreground">下次 {when(next.nextRun)}，之后 {when(next.following)}</p>}
          <div className="space-y-1.5">
            <span className="font-medium">补充范围</span>
            <div role="group" aria-label="补充范围" className="grid grid-cols-2 gap-1 rounded-2xl bg-black/[0.04] p-1 dark:bg-white/[0.06]">
              {([['after','追加新消息'],['both','两边都补']] as const).map(([value,label])=><button key={value} type="button" aria-pressed={draft.direction===value}
                className="rounded-xl px-1 py-1.5 text-[13px] text-foreground/80 aria-pressed:bg-background aria-pressed:text-foreground aria-pressed:shadow-sm dark:aria-pressed:bg-white/15"
                onClick={()=>setDraft({...draft,direction:value})}>{label}</button>)}
            </div>
          </div>
          <label className="flex items-center justify-between gap-3">
            <span><span className="block font-medium">先刷新快照</span><span className="block text-xs text-muted-foreground">需要电脑微信保持登录；关闭后只使用当前快照。</span></span>
            <Switch checked={draft.refreshSnapshot} onCheckedChange={value=>setDraft({...draft,refreshSnapshot:value})}/>
          </label>
          <label className="flex items-center justify-between gap-3"><span className="font-medium">启用</span>
            <Switch checked={draft.enabled} onCheckedChange={value=>setDraft({...draft,enabled:value})}/></label>
          <div className="space-y-2">
            <span className="font-medium">HTML 归档</span>
            {draft.archives.length?<ul className="space-y-1">{draft.archives.map(a=><li key={a.id} className="flex items-center gap-2 rounded-lg bg-muted/50 px-3 py-1.5">
              <span className="min-w-0 flex-1"><span className="block truncate font-medium">{a.name}</span><span className="block truncate text-xs text-muted-foreground">{a.path}</span></span>
              <Button size="sm" variant="ghost" className="h-7 w-7 rounded-full p-0" aria-label={'移除 '+a.name} onClick={()=>setDraft({...draft,archives:draft.archives.filter(x=>x.id!==a.id)})}><X className="w-3.5 h-3.5"/></Button>
            </li>)}</ul>:<p className="text-xs text-muted-foreground">选择未压缩的 HTML 归档文件夹，批量归档请选择总目录。</p>}
            <div className="flex flex-wrap gap-2">
              <Button size="sm" variant="outline" className="rounded-full" disabled={picking} onClick={pickFolder}>
                {picking?<Loader size={12} className="mr-1.5"/>:<FolderSearch className="w-3.5 h-3.5 mr-1.5"/>}选择归档文件夹</Button>
              {!!eligible.length&&<Button size="sm" variant="ghost" className="rounded-full" disabled={picking} aria-expanded={fromTasks} onClick={()=>setFromTasks(!fromTasks)}>从任务记录添加</Button>}
            </div>
            {fromTasks&&<ul className="max-h-40 overflow-y-auto rounded-lg border border-black/[0.06] dark:border-white/[0.08]">{eligible.map(t=><li key={t.id}>
              <button type="button" className="w-full truncate px-3 py-1.5 text-left hover:bg-black/[0.04] dark:hover:bg-white/[0.06]" onClick={()=>void pickTask(t.id)}>{t.title}</button>
            </li>)}</ul>}
          </div>
          {formError&&<p role="alert" className="break-words text-sm text-red-700 dark:text-red-300">{formError}</p>}
        </div>}
        <div className="flex justify-end gap-2">
          <Button variant="ghost" disabled={saving} onClick={()=>setEditorOpen(false)}>取消</Button>
          <Button disabled={saving||!draft?.archives.length||picking} onClick={save}>{saving?'正在保存…':'保存'}</Button>
        </div>
      </DialogContent>
    </Dialog>
    <Dialog open={!!removing} onOpenChange={open=>{if(!open)setRemoving(null)}}>
      <DialogContent frosted triggerShape={removeShape} className="max-w-md p-6 space-y-4">
        <DialogTitle>删除定时任务</DialogTitle>
        <p className="text-[13px] text-muted-foreground leading-relaxed">删除「{removing?.name}」及其运行记录。已导出的归档和任务记录都会保留。</p>
        <div className="flex justify-end gap-2">
          <Button variant="ghost" className="rounded-full" onClick={()=>setRemoving(null)}>取消</Button>
          <Button className="rounded-full" disabled={!!busy} onClick={remove}>确认删除</Button>
        </div>
      </DialogContent>
    </Dialog>
  </div>
}
