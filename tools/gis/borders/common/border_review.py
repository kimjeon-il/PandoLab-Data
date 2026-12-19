"""Local historical boundary review. Default stdout is intentionally compact."""
import argparse
import importlib
import json
import sys
from pathlib import Path

from history_sources import database, index_sources, search
import history_arcs as arcs
import history_review as scoped


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode',choices=['index','find','check','changes','arcs','approve','draft','link','vertices','preview','save','retry'])
    parser.add_argument('id',nargs='?')
    parser.add_argument('date',nargs='?')
    parser.add_argument('--review',type=Path,default=Path(__file__).with_name('workbench'))
    parser.add_argument('--term',action='append')
    parser.add_argument('--filter',action='append',default=[])
    parser.add_argument('--format',default='')
    parser.add_argument('--bbox',nargs=4,type=float)
    parser.add_argument('--peer')
    parser.add_argument('--base')
    parser.add_argument('--before')
    parser.add_argument('--input',type=Path)
    parser.add_argument('--output',type=Path)
    parser.add_argument('--full',action='store_true')
    args=parser.parse_args()
    sys.path.insert(0,str(args.review.resolve()))
    r=importlib.import_module('review')
    rev=r.head()
    if args.mode=='link':
        from urllib.parse import urlparse,unquote
        state=json.loads(unquote(urlparse(args.id).fragment))
        rev=r.reference_revision(rev,state['revision'])
        rows=r.base_catalog(rev)[0]['rows']
        q=dict(id=state['id'],date=state['date'],revision=rev,rev=rev+':'+rev,tol=.25)
        if state.get('before'):q.update(before=state['before'],referenceRevision=state.get('base') or rev)
        result=dict(view=state,review=r.request('/review',q)) if q['id'] else dict(view=state)
        if q['id'] and state.get('before'):
            difference=r.request('/difference',q)
            result['difference']={k:difference[k] for k in ('gained','lost')}
        from compare import active
        if state.get('hierarchy')=='children' and any((rel:=active(o['parents'],q['date'])) and rel[2]==q['id'] for o in rows):
            result['coverage']=r.request('/check',dict(q,issues=True,compare=False,coverageOnly=True))
    elif args.mode in ('vertices','preview','save','retry'):
        if not args.input:parser.error('Explicit --input JSON required')
        payload=json.loads(args.input.read_text(encoding='utf8'))
        if args.mode=='save' and 'request' in payload:
            payload=dict(payload['request'],stamp=payload['stamp'],evidence=payload['evidence'],reason=payload['reason'])
        result=r.request('/'+args.mode,payload)
    elif args.mode in ('index','find','approve'):
        with database() as db:
            result=index_sources(db,rev)
            if args.mode=='find':
                terms=args.term or [args.id]
                if args.id and not args.term:
                    for row in r.base_catalog(rev)[0]['rows']:
                        if row['id']==args.id:
                            terms.extend([row['base'],*[n[2] for n in row['names'] if n[2]]])
                found=search(db,list(dict.fromkeys(terms)),args.date or '',args.bbox,args.format,filters=args.filter)
                result=found if args.full else [dict(path=x['path'],hash=x['sha256'][:12],restricted=x['restricted']) for x in found]
            if args.mode=='approve':
                if not args.input:parser.error('Explicit --input decision required')
                rule=json.loads(args.input.read_text(encoding='utf8'))
                rule['line']=arcs.approve(db,rule)
                path=r.HERE/'boundary-approvals.json'
                existing=scoped.load_rules(r,db)
                if any(t['arc']==rule['arc'] and t['start']==rule['start'] and t['end']==rule['end'] for t in existing):
                    raise ValueError('Already registered')
                temp=path.with_suffix('.json.pending')
                with temp.open('x',encoding='utf8') as out:json.dump([*existing,rule],out,ensure_ascii=False,indent=2)
                temp.replace(path)
                result=dict(registered=rule['arc'])
    else:
        if not args.id or not args.date:parser.error('Object ID and YYYY-MM-DD required')
        if args.mode=='draft' and not args.output:parser.error('--output new.geojson required')
        if args.mode=='arcs' and not args.peer:parser.error('--peer required')
        if args.mode=='changes' and not args.base:parser.error('--base required')
        q={'rev':rev+':'+rev,'date':args.date,'id':args.id,'mode':args.mode,
           'draft':args.mode=='draft','peer':args.peer,'before':args.before or args.date}
        if args.base:
            candidates=[x['rev'] for x in r.revisions(rev) if x['rev'].startswith(args.base)]
            if len(candidates)!=1:parser.error('Choose an unambiguous comparison revision')
            q['referenceRevision']=candidates[0]
        if args.mode=='arcs':r.request('/review',dict(q,mode='check'))
        result=r.request('/review',q)
        if args.mode=='draft':
            geos=result.pop('draft')
            with args.output.open('x',encoding='utf8') as out:
                json.dump(dict(type='FeatureCollection',features=[
                    dict(type='Feature',id=name,properties=dict(date=args.date,revision=rev,applied=result['applied']),geometry=geo)
                    for name,geo in geos.items()]),out,ensure_ascii=False)
        if not args.full and args.mode in ('check','draft'):result=scoped.short(result)
    if args.mode=='changes' and not args.full:
        periods=result['periods']
        result=dict(owner=args.id,count=len(periods),periods=[{'date':v['date'],'summary':v['summary']} for v in periods],
                    issues=[dict(date=v['date'],**x) for v in periods for x in v.get('issues',[])][:4])
    print(json.dumps(result,ensure_ascii=False,separators=(',',':')))


if __name__=='__main__':
    main()
