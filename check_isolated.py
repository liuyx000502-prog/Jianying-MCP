from pathlib import Path
import os,sys,subprocess,tempfile
root=Path(__file__).resolve().parent
suites=['test_local_check.py', 'test_e2e.py', 'test_revision.py', 'test_export_check.py', 'test_native.py', 'test_tracks.py', 'test_resources.py', 'test_v25.py', 'test_v26.py', 'test_v27.py', 'test_v28.py', 'test_v32.py', 'test_v33.py', 'test_v34.py', 'test_v341.py', 'test_native_text.py','test_consistency.py']
failed=[]
for suite in suites:
    with tempfile.TemporaryDirectory(prefix='jy-qa-') as temp:
        home=Path(temp).resolve()
        for folder in ('drafts','cache'):(home/folder).mkdir()
        env=dict(os.environ,TEMP=str(home),TMP=str(home),LOCAL_JIANYING_HOME=str(home),
            LOCAL_JIANYING_DRAFTS_DIR=str(home/'drafts'),LOCAL_JIANYING_CACHE_DIR=str(home/'cache'))
        print('RUN',suite,flush=True)
        r=subprocess.run([sys.executable,'-E','-s','-B','-X','utf8',suite],cwd=root,env=env)
        if r.returncode:failed.append(suite)
if failed:sys.exit('FAILED: '+', '.join(failed))
print('PASS - all',len(suites),'isolated suites')

