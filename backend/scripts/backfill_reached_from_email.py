# One-off, run 2026-12-11 on linkedtrust_crm: cards with a filed email but no contacted date.
# Dry run by default; --write to apply. Needs ODOO_* env

import sys, collections, json
import xmlrpc.client, os
url=os.environ.get('ODOO_URL','http://localhost:8069'); db=os.environ.get('ODOO_DB','linkedtrust_crm'); user=os.environ.get('ODOO_USER','admin')
pwd=os.environ.get('ODOO_API_KEY') or os.environ['ODOO_PASSWORD']
uid=xmlrpc.client.ServerProxy(url+'/xmlrpc/2/common').authenticate(db,user,pwd,{})
M=xmlrpc.client.ServerProxy(url+'/xmlrpc/2/object',allow_none=True)
def x(model,meth,*a,**k): return M.execute_kw(db,uid,pwd,model,meth,list(a),k)

DRY = '--write' not in sys.argv
msgs = x('mail.message','search_read',['|',['model','=','crm.lead'],['model','=','res.partner'],['message_type','=','email']],fields=['model','res_id','date'])
lead_ids = {m['res_id'] for m in msgs if m['model']=='crm.lead'}
part_ids = {m['res_id'] for m in msgs if m['model']=='res.partner'}
leads = {l['id']:l for l in x('crm.lead','search_read',[['id','in',list(lead_ids)]],fields=['email_from','partner_id'],context={'active_test':False})}
parts = {p['id']:p for p in x('res.partner','search_read',[['id','in',list(part_ids)]],fields=['email'],context={'active_test':False})}
latest = {}  # address -> latest date
for m in msgs:
    if m['model']=='crm.lead':
        l = leads.get(m['res_id']); addr = l and l['email_from']
    else:
        p = parts.get(m['res_id']); addr = p and p['email']
    if not addr: continue
    addr = addr.strip().lower()
    latest[addr] = max(latest.get(addr,''), m['date'][:10])
team = {(u.get(k) or '').lower() for u in x('res.users','search_read',[['share','=',False]],fields=['login','email']) for k in ('login','email')} | {'gvelez17@gmail.com'}
for t in team: latest.pop(t, None)
stages = x('crm.stage','search_read',[],fields=['id'],order='sequence, id'); first, second = stages[0]['id'], stages[1]['id']
n = 0; touched = []; before = []
for addr, d in sorted(latest.items()):
    rows = x('crm.lead','search_read',['|',['email_normalized','=',addr],['partner_id.email','=ilike',addr]],fields=['id','name','stage_id','last_outreach_date'])
    for r in rows:
        vals = {}
        if (r['last_outreach_date'] or '') < d: vals['last_outreach_date'] = d
        if r['stage_id'] and r['stage_id'][0]==first: vals['stage_id'] = second
        if vals:
            n += 1; touched.append((r['id'], addr, d, r['stage_id'][1] if r['stage_id'] else '', r['name'][:50]))
            if not DRY: before.append(r); x('crm.lead','write',[r['id']],vals)
print(('DRY ' if DRY else 'WROTE ')+str(n)+' cards, '+str(len(latest))+' addresses')
for t in touched: print(t)

if not DRY: json.dump(before, open('backfill-before.json','w'))
