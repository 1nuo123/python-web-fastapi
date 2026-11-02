import asyncio,hashlib,json,logging,sys
from pathlib import Path
from uuid import uuid4
from datetime import datetime,UTC
import httpx
sys.path.insert(0,str(Path.cwd()))
from scripts.codex.acceptance import windows_connection as entry
from scripts.codex.verify_compatibility_release import implementation_digest,binary_evidence
from src.infrastructure.codex_agent.app_server_process_supervisor import AppServerProcessSupervisor
root=Path('artifacts/codex-connection/upgrade-0.166.0/release-evidence')
output=root/'msi-http-product-chain.json'
binary=r'C:\Users\ThinkPad\AppData\Roaming\npm\node_modules\@openai\codex\node_modules\@openai\codex-win32-x64\vendor\x86_64-pc-windows-msvc\bin\codex.exe'
exe=Path('.tmp/agent-0.1.48-msi-extracted/payload/codex-remote-agent.exe').resolve()
observation={'started_at':datetime.now(UTC).isoformat(),'passed':False,'implementation_digest':implementation_digest(),'client_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),'cli_provenance':binary_evidence(binary),'executable_sha256':hashlib.sha256(exe.read_bytes()).hexdigest(),'stages':[],'cleanup':{}}
def save(): output.write_text(json.dumps(observation,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
original_binary=entry.binary_acceptance
original_until=entry.until
async def business(directory,settings,app,boundary,report):
    done=False
    async def observe_ready(predicate,**kwargs):
        nonlocal done
        await original_until(predicate,**kwargs)
        if done or predicate.__name__!='ready': return
        done=True
        host=str(settings.agent.host_id)
        origin=settings.agent.control_plane_api_url
        async with httpx.AsyncClient(base_url=origin,verify=str(settings.agent.ca_certificate_path),trust_env=False,timeout=40) as client:
            login=await client.post('/auth/browser/token',json={'username':'admin','password':'admin'},headers={'Origin':origin})
            login.raise_for_status()
            client.headers.update({'Authorization':'Bearer '+login.json()['data']['access_token'],'Origin':origin})
            async def request(method,path,**kwargs):
                response=await client.request(method,path,**kwargs)
                response.raise_for_status()
                return response.json()['data']
            workspaces=await request('GET',f'/codex/hosts/{host}/workspaces')
            workspace=next(w for w in workspaces['items'] if w['agent_workspace_key']=='acceptance')
            observation['host_id']=host
            observation['workspace_id']=workspace['workspace_id']
            observation['execution_preferences']=await request('GET',f"/codex/hosts/{host}/workspaces/{workspace['workspace_id']}/preferences")
            preferences=observation['execution_preferences']['effective_preferences']
            execution={'model':preferences['requested']['model'],'reasoning_effort':preferences['requested']['reasoning_effort'],'sandbox_mode':preferences['sandbox_mode'],'approval_policy':preferences['approval_policy']}
            key=str(uuid4())
            observation['thread_create_idempotency_key']=key
            save()
            accepted=await request('POST',f'/codex/hosts/{host}/threads',headers={'Idempotency-Key':key},json={'workspace_id':workspace['workspace_id'],'execution':execution})
            observation['thread_receipt']=accepted
            save()
            async def operation(identity):
                async with asyncio.timeout(60):
                    while True:
                        result=await request('GET',f'/codex/hosts/{host}/operations/{identity}')
                        if result['status']=='completed': return result
                        if result['status'] in {'failed','outcome_unknown','rejected','expired'}: raise RuntimeError(str(result))
                        await asyncio.sleep(0.5)
            created=await operation(accepted['operation_id'])
            thread=created['thread_id']
            if not thread: raise ValueError('Product operation has no thread identity')
            observation['thread_id']=thread
            observation['stages'].append('public HTTP thread creation; operation result received')
            turn_key=str(uuid4())
            observation['turn_client_operation_id']=turn_key
            save()
            accepted=await request('POST',f'/codex/hosts/{host}/threads/{thread}/turns',headers={'Idempotency-Key':turn_key},json={'client_operation_id':turn_key,'execution':execution,'message':'Reply exactly MSI_HTTP_CHAIN_OK. Do not invoke tools, read or modify files, or access network.'})
            observation['turn_receipt']=accepted
            save()
            completed=await operation(accepted['operation_id'])
            observation['turn_operation_result']=completed
            observation['stages'].append('public HTTP turn submission; same operation result completed')
            save()
            async with asyncio.timeout(180):
                while True:
                    try:
                        snapshot=await request('GET',f'/codex/hosts/{host}/threads/{thread}',params={'include_history':'true','history_limit':50})
                    except httpx.HTTPStatusError as error:
                        if error.response.status_code != 504:
                            raise
                        observation.setdefault('history_read_timeouts',[]).append({'observed_at':datetime.now(UTC).isoformat(),'status':504,'body':error.response.text,'thread_id':thread,'turn_operation_id':accepted['operation_id']})
                        save()
                        await asyncio.sleep(1)
                        continue
                    observation['last_history_observation']={'observed_at':datetime.now(UTC).isoformat(),'turns':[{'turn_id':t.get('turn_id'),'status':t['status']} for t in snapshot['turns']],'item_count':len(snapshot['items'])}
                    save()
                    answers=[item for item in snapshot['items'] if item['header']['detail_kind']=='agent_message' and 'MSI_HTTP_CHAIN_OK' in item['detail'].get('text','')]
                    if snapshot['turns'] and all(t['status']=='completed' for t in snapshot['turns']) and answers: break
                    if any(t['status']=='failed' for t in snapshot['turns']): raise RuntimeError('Product turn failed: '+str(snapshot['turns']))
                    await asyncio.sleep(1)
            observation['terminal_turns']=snapshot['turns']
            observation['item_count']=len(snapshot['items'])
            observation['assistant_output']=answers[-1]['detail']['text']
            users=[i for i in snapshot['items'] if i['header']['detail_kind']=='user_message']
            if len(users)!=1 or str(users[0]['header'].get('client_operation_id'))!=turn_key:
                raise ValueError('Product history lost or duplicated original client operation identity')
            observation['stages'].append('authoritative HTTP history received terminal and assistant output with original user identity')
            save()
    entry.until=observe_ready
    try: await original_binary(directory,settings,app,boundary,report)
    finally: entry.until=original_until
async def ignored(*args): pass
async def cleanup():
    thread=observation.get('thread_id')
    if not thread: return
    supervisor=AppServerProcessSupervisor(codex_binary=binary,max_line_bytes=8*1024*1024,notification_handler=ignored,request_handler=ignored,warning_handler=ignored,logger=logging.getLogger('http-chain-cleanup'))
    try:
        handle=await supervisor.start()
        history=await handle.client.request('thread/read',{'threadId':thread,'includeTurns':True},timeout_seconds=30)
        turns=history['thread']['turns']
        if not turns or not all(t['status']=='completed' for t in turns): raise RuntimeError('Persisted turn is not completed; preserve request instead of deleting it')
        if 'MSI_HTTP_CHAIN_OK' not in json.dumps(turns): raise RuntimeError('Persisted output missing')
        observation['stages'].append('fresh real App Server confirms persistent terminal history')
        key=str(uuid4())
        observation['cleanup']['delete_request']={'thread_id':thread,'operation_id':key}
        save()
        await handle.client.request('thread/delete',{'threadId':thread},timeout_seconds=30,operation_id=key)
        observation['cleanup']['thread_deleted']=True
    finally:
        await supervisor.stop()
        observation['cleanup']['cleanup_process_stopped']=True
        save()
async def main():
    entry.binary_acceptance=business
    sys.argv=['windows_connection.py','--binary','--codex-version=0.166.0','--codex-bin='+binary,'--executable='+str(exe),'--acceptance-report='+str((root/'msi-http-product-chain-binary.json').resolve())]
    try:
        await entry.main()
        observation['passed']=True
    except BaseException as error:
        observation['error']=f'{type(error).__name__}: {error}'
        raise
    finally:
        try: await cleanup()
        except BaseException as error:
            observation['cleanup_error']=f'{type(error).__name__}: {error}'
            observation['passed']=False
        observation['completed_at']=datetime.now(UTC).isoformat()
        save()
if __name__=='__main__': asyncio.run(main())
