"""Isolated launcher regression checks; never touches real VPN or network."""
import os,subprocess,tempfile,pathlib
script=str(pathlib.Path(__file__).with_name('update_with_wireguard.sh'))
if os.geteuid()==0:
 print('SKIP: wrapper intentionally rejects root; run as an ordinary user.')
 raise SystemExit(0)
for case,initial,dns,core_exit,expected,expected_vpn,remote in [
 ('works',1,1,0,0,1,0),('broken',1,0,0,0,1,0),('core-fails',1,0,42,42,1,0),('already-off',0,1,0,0,0,0),('no-dns-off',0,0,0,1,0,0),('ssh-refuse',1,0,0,1,1,1)]:
 with tempfile.TemporaryDirectory() as d:
  p=pathlib.Path(d); b=p/'bin';b.mkdir();(p/'vpn').write_text(str(initial));(p/'dns').write_text(str(dns))
  def f(n,s):
   x=b/n;x.write_text('#!/bin/bash\n'+s+'\n');x.chmod(0o755)
  f('ip','[[ "$(cat "$TEST/vpn")" = 1 ]]')
  f('timeout','shift; "$@"')
  f('getent','[[ "$(cat "$TEST/dns")" = 1 ]] || { [[ "$(cat "$TEST/vpn")" = 0 && "$TEST_CASE" != no-dns-off ]]; }')
  f('systemctl','[[ "$1" == is-active ]] && exit 0; if [[ "$1" == stop ]]; then echo 0 > "$TEST/vpn"; echo down >> "$TEST/log"; else echo 1 > "$TEST/vpn"; echo up >> "$TEST/log"; fi')
  f('sudo','[[ "$1" = -v ]] && exit 0; "$@"')
  f('resolvectl','exit 0')
  core=p/'update-inventory-core.sh';core.write_text('#!/bin/bash\necho core >> "$TEST/log"\nexit '+str(core_exit)+'\n');core.chmod(0o755)
  env=dict(os.environ,PATH=str(b)+':'+os.environ['PATH'],HOME=d,TEST=d,TEST_CASE=case)
  for k in ['SSH_CONNECTION','SSH_CLIENT','SSH_TTY']:env.pop(k,None)
  if remote:env['SSH_CONNECTION']='test'
  res=subprocess.run([script],env=env,capture_output=True,text=True)
  log=(p/'log').read_text() if (p/'log').exists() else ''
  assert res.returncode==expected,(case,res.returncode,res.stdout,res.stderr)
  assert int((p/'vpn').read_text())==expected_vpn,case
  if case in ('broken','core-fails'):assert log=='down\ncore\nup\n',log
  else: assert 'down' not in log and 'up' not in log, log
  print(case,'PASS')
