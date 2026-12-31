import sys
import subprocess
import unittest
from pathlib import Path

from shapely.geometry import LineString, MultiLineString, Polygon
from shapely.ops import unary_union

common = Path(__file__).resolve().parents[3] / 'tools/gis/borders/common'
sys.path[:0] = [str(common), str(common / 'workbench')]
import compare
from history_review import return_spur_edges, visible_stroke_changes


class ReviewStrokeDisplay(unittest.TestCase):
    def test_date_switch_joins_only_current_batches(self):
        script = r'''
        const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
        const src=fs.readFileSync(process.argv[1],'utf8');
        let release;
        const gate=new Promise(resolve=>{release=resolve}),groups=[];
        const ctx={seq:1,cache:new Map(),inflight:new Map(),
          parse:()=>[1],api:async(_,{ids})=>{
            groups.push(ids);
            await gate;
            const buf=new ArrayBuffer(8*ids.length),v=new DataView(buf);
            ids.forEach((_,i)=>v.setUint32(i*8,4,true));
            return buf;
          }};
        const load=vm.runInNewContext(src.slice(src.indexOf('async function fetchPaths('),
          src.indexOf('// Rank immutable paths'))+'\nloadShapes',ctx);
        (async()=>{
          const rows=Array.from({length:30},(_,i)=>({h:'x'+i}));
          const old=load(rows,{},()=>{});
          await new Promise(setImmediate);
          ctx.seq++;
          const next=[rows[0],{h:'draft',draft:true}];
          const current=load(next,{},()=>{});
          release();
          await Promise.all([old,current]);
          await load(next,{},()=>{});
          assert.equal(groups.length,1);
          assert(ctx.cache.has('x0')&&!ctx.cache.has('x29')&&!ctx.cache.has('draft'));
          assert.equal(ctx.inflight.size,0);
        })().catch(error=>{console.error(error);process.exitCode=1});
        '''
        subprocess.run(['node','-e',script,str(common / 'workbench/map.js')],check=True)

    def test_workbench_only_strokes_the_boundary_not_a_returning_spur(self):
        script = r'''
        const fs = require('node:fs');
        const vm = require('node:vm');
        class Path {
          constructor(){ this.points=[]; }
          moveTo(x,y){ this.points.push([x,y]); }
          lineTo(x,y){ this.points.push([x,y]); }
          closePath(){}
        }
        const file = fs.readFileSync(process.argv[1], 'utf8');
        const fn = file.slice(file.indexOf('function parse('), file.indexOf('const comparing='));
        const result=vm.runInNewContext(fn + 'parse([1,8, 0,0, 4,0, 4,1, 5,1, 4,1, 4,4, 0,4, 0,0])[0]', {Path2D:Path});
        if(!result.path.points.some(([x,y])=>x===5&&y===1))throw Error('fill geometry was modified');
        if((result.outline||result.path).points.some(([x,y])=>x===5&&y===1))throw Error('out-and-back spike remained in the outline');
        if(!(result.outline||result.path).points.some(([x,y])=>x===4&&y===1))throw Error('shared attachment point was removed');
        for(const xy of [[0,0, 6,0, 6,0, 4,0, 4,4, 0,4, 0,0],
                         [6,0, 4,0, 4,4, 0,4, 0,0, 6,0],
                         [0,0, 4,0, 5,1, 6,2, 5,1, 4,0, 4,4, 0,4, 0,0]]){
          const p=vm.runInNewContext(fn+'parse(input)[0]',{Path2D:Path,input:new Float32Array([1,xy.length/2,...xy])});
          if(p.outline.points.some(([x])=>x>4)||!p.path.points.some(([x])=>x>4))throw Error('projected fold');
        }
        const thin=vm.runInNewContext(fn+'parse([1,6,0,0,6,0,4,0.00001,4,4,0,4,0,0])[0]',{Path2D:Path});
        if(thin.outline)throw Error('real narrow corner removed');
        '''
        receipt = subprocess.run(['node', '-e', script, str(common / 'workbench/map.js')],
                                 capture_output=True, encoding='utf-8')
        self.assertEqual(receipt.returncode,0,receipt.stderr)

    def test_child_selection_only_adds_one_dashed_internal_boundary(self):
        script = r'''
        const fs=require('node:fs'), vm=require('node:vm'), assert=require('node:assert/strict');
        const file=fs.readFileSync(process.argv[1],'utf8');
        class Path {
          constructor(){this.lines=[]}
          addPath(p){this.lines.push(...p.lines)}
          moveTo(x,y){this.at=this.first=[x,y]}
          lineTo(x,y){
            if(x!==this.at[0]||y!==this.at[1])this.lines.push([this.at,[x,y]].sort().join('|'));
            this.at=[x,y];
          }
          closePath(){this.lineTo(...this.first)}
        }
        const lines=[],fills=[],hierarchy={checked:true};
        const ctx=new Proxy({
          dash:[],setLineDash(dash){this.dash=dash},
          stack:[],save(){this.stack.push(this.dash)},restore(){this.dash=this.stack.pop()},
          fill(){fills.push(this.fillStyle)},
          stroke(path){
            for(const edge of path.lines)lines.push([edge,this.lineWidth*2,this.dash.map(d=>d*2).join()]);
          },
          isPointInPath(path,x,y){return x>0&&x<8&&y>0&&y<4}
        },{get:(obj,k)=>obj[k]??(()=>{})});
        const view={ctx,assert,lines,fills,hierarchy,Path2D:Path,edit:null,x:4,y:2,z:2,W:100,H:100,
          el:id=>id==='hierarchy'?hierarchy:{checked:false},drawPhoto(){}};
        const render=file.slice(0,file.indexOf('function repaint('));
        vm.runInNewContext(render+`
          const row=(id,parent,...points)=>({id,parent,parts:parse([1,points.length/2,...points])});
          const parent=row('P','',0,0,4,0,8,0,8,4,4,4,0,4,0,0);
          const west=row('W','P',4,4,0,4,0,0,4,0,4,4);
          const east=row('E','P',4,4,8,4,8,0,4,0,4,4);
          const other=row('F','',8,0,10,0,10,4,8,4,8,0);
          const rows=[parent,other,west,east];
          const check=(edge,style)=>assert.equal(JSON.stringify(lines.filter(l=>l[0]===edge).map(l=>l.slice(1))),JSON.stringify(style),edge);
          const solid=[[.72,'']],dash=[[1.1,'3,2']];
          roomIds.add('W');paint(rows,'W');
          assert.equal(new Set(fills).size,1);
          check('4,0|4,4',dash);
          check('8,0|8,4',solid);
          check('0,4|4,4',solid);
          lines.length=0;hierarchy.checked=false;paint(rows,'');
          check('4,0|4,4',[]);check('8,0|8,4',solid);
          lines.length=0;hierarchy.checked=true;
          const island=row('I','P',11,0,12,0,12,1,11,1,11,0);
          const inset=row('C','P',1,1,2,1,2,2,1,2,1,1);
          paint([parent,inset,island],'C');
          check('1,1|2,1',dash);check('11,0|12,0',solid);
          lines.length=0;
          paint([{...west,parent:''},{...east,parent:'W'}],'E');
          check('4,0|4,4',dash);
          lines.length=0;
          paint([{...west,parent:''},{...east,parent:''}],'E');
          check('4,0|4,4',solid);
        `,view);
        '''
        receipt = subprocess.run(['node','-e',script,str(common / 'workbench/map.js')],
                                 capture_output=True,encoding='utf-8')
        self.assertEqual(receipt.returncode,0,receipt.stderr)

    def test_selection_reuses_map_and_replaces_changed_territories(self):
        script = r'''
        const fs=require('node:fs'), vm=require('node:vm'), assert=require('node:assert/strict');
        const file=fs.readFileSync(process.argv[1],'utf8');
        const fills=[],strokes=[];
        const ctx=new Proxy({
            fill(path){fills.push([path,this.fillStyle])},
            stroke(path){strokes.push(path)}
        },{get:(target,key)=>target[key]??(()=>{})});
        const cv={clientWidth:600,clientHeight:300,getContext:()=>ctx};
        const view={
          ctx,cv,assert,fills,strokes,boxes:[[]],x:0,y:0,z:1,W:0,H:0,devicePixelRatio:1,
          document:{createElement:()=>({...cv})},Path2D:class{rect(){}},
          el:()=>({hidden:true,checked:false}),edit:null,pinch:null,scopedResult:null,
          drawPhoto(){},drawEdit(){}
        };
        const render=file.slice(0,file.indexOf('function repaint('));
        vm.runInNewContext(render+`
          const row=(id,a,h)=>({id,h,parts:[{a,b:0,c:a+8,d:8,path:h}]});
          active=[row('A',-150,'west'),row('B',150,'east')];
          draw();
          assert.equal(strokes.join(','),'west,east');
          fills.length=strokes.length=0;
          picked='B';draw();
          assert.equal(fills.length,1);
          assert.equal(fills[0][0],'east');
          assert.equal(fills[0][1],'#ffdf99');
          assert.equal(strokes.join(','),'east');
          scopedResult={issueAreaPaths:[]};draw();
          assert.equal(strokes.length,1);
          active=active.map(o=>({...o}));
          picked='A';draw();
          assert.equal(strokes.join(','),'east,west');
          active=[active[0],row('B',150,'edited')];draw();
          assert.ok(strokes.includes('edited'));
        `,view);
        '''
        receipt = subprocess.run(['node','-e',script,str(common / 'workbench/map.js')],
                                 capture_output=True,encoding='utf-8')
        self.assertEqual(receipt.returncode,0,receipt.stderr)

    def test_wgs84_numerical_return_is_found_but_a_real_wedge_is_not(self):
        start=(4,1)
        tip=(5,1)
        returned=(4,1+1e-12)
        outer=[(0,0),(4,0),start,tip,returned,(4,4),(0,4)]
        tiny=return_spur_edges(Polygon(outer))
        self.assertEqual(tiny, {tuple(sorted((start,tip))), tuple(sorted((returned,tip)))})
        outer[4]=(4,1.01)
        self.assertFalse(return_spur_edges(Polygon(outer)))

    def test_true_border_still_reaches_the_coastal_contact(self):
        coast = LineString([(0, 0), (4, 0)])
        tail = [(0, 0.01), (4, 0)]
        border = [(4, 0), (4, 5)]
        lines = visible_stroke_changes(MultiLineString([tail, border]), coast, 10)
        self.assertEqual([list(line.coords) for line in lines], [border])

    def test_large_neighbor_keeps_joining_edges_and_junction_rays(self):
        import history_arcs as arcs
        from shapely.geometry import MultiPolygon
        local = Polygon([(0, 0), (1, 0), (1, 1), (1, 2), (0, 2)])
        neighbor = Polygon([(1, 2), (1, 1), (1, 0), (4, 0), (4, 2)])
        islands = [Polygon([(x, 0), (x+1, 0), (x, 1)]) for x in range(10, 1110, 2)]
        large = MultiPolygon([neighbor, *islands])
        edges = arcs.edges(large, local.bounds)
        self.assertIn(((1, 0), (4, 0)), edges)
        self.assertNotIn(((1, 0), (1, 2)), edges)
        stops = {(1, 1)}
        self.assertEqual(list(arcs.runs(local, large, stops)),
                         [[(1, 0), (1, 1)], [(1, 1), (1, 2)]])

    def test_unchanged_coastal_tail_is_not_a_change_stroke(self):
        # Coastal noding shifts the display stroke by less than half a metre.
        old = [(0, 0), (10, 0), (10, 4), (0, 4), (0, 0)]
        new = [(4, 0.0000004), (4.4, 0.0000003), (10, 0), (10, 4), (4, 4), (4, 0.0000004)]
        rows = [{'id': 'O', 'life': [['1915-01-01', '', 'O']],
                 'geo': [['1915-01-01', '1920-08-09', 'old'], ['1920-08-10', '', 'new']]}]
        before = compare.geometry_key(rows, 'O', '1920-08-09', 'edition')
        after = compare.geometry_key(rows, 'O', '1920-08-10', 'edition')
        self.assertIsNone(compare.geometry_key(rows, 'O', '1914-12-31', 'edition'))
        def load(revision,owner,day):
            return [old if day=='1920-08-09' else new]
        answer = compare.difference('O', before, after, 'test', load)
        self.assertIs(answer, compare.difference('O', before, after, 'test', load))
        reverse = compare.difference('O', after, before, 'test', load)
        self.assertAlmostEqual(reverse['gained'], answer['lost'])
        self.assertIsNot(answer, compare.difference('O', before, after, 'other', load))
        ink = unary_union([LineString(path) for path in answer['paths']])
        unchanged=compare._panel(LineString([(4.4, 0), (10, 0)]))
        moved=compare._panel(LineString([(0, 0), (3.99, 0)]))
        self.assertLess(ink.intersection(unchanged).length, 1e-8)
        self.assertAlmostEqual(ink.intersection(moved).length,moved.length)
        self.assertGreater(answer['lost'], 0)

    def test_gap_review_keeps_real_wedge_without_remote_or_collinear_noise(self):
        from unittest.mock import patch
        import shapely as sh
        # One side has an additional cut on the diagonal. A distant pair
        # of islands spans the gap's bounds but cannot close the opening.
        a,b,c=(10,45),(11,46),(12,47)
        raw={'A':Polygon([a,b,c,(10,47)]),'B':Polygon([a,c,(12,45)]),
             'C':sh.MultiPolygon([sh.box(1,30,2,31),sh.box(20,50,21,51)])}
        rows=[dict(id=k,life=[['1900','']],geo=[['1900','',k]],parents=[]) for k in raw]
        def paths(revision,owner,day):
            self.assertNotEqual(owner,'C')
            return [list(raw[owner].exterior.coords)]
        def inspect():
            return compare.check(rows,dict(id='A',date='1945-06-08',issues=True),
                lambda k:(raw[k],None),[],None,raw.get,comparison_paths=paths)
        with patch.object(compare,'water',sh.STRtree([])),patch.object(compare,'issue_numbers',return_value=['1']):
            matched=inspect()
            self.assertEqual((matched['overlaps'],matched['gapRepairs']),([],[]))
            raw['A']=Polygon([a,(11,46.000000001),c,(10,47)])
            gap,=inspect()['gapRepairs']
            self.assertGreater(gap['km2'],0)
            raw['A']=Polygon([a,(11,45.999999999),c,(10,47)])
            overlap,=inspect()['overlaps']
            self.assertGreater(overlap['km2'],0)

    def test_exact_delta_rejects_split_noise_but_keeps_a_subpixel_transfer(self):
        a,b,c=(12,46),(13,47),(13,46)
        # Two distinct cuts with the same binary64 projection.
        p=('37/3','139/3')
        q=('37000000000000000001/3000000000000000000','139000000000000000001/3000000000000000000')
        self.assertEqual(float(compare.Fraction(p[0])),float(compare.Fraction(q[0])))
        paths={'then':[[a,p,q,b,c,a]],'now':[[c,b,a],[a,c]],
               'shift':[[a,(12.5,46.5000000001),b,c,a]]}
        def load(rev,owner,day):return paths[day]
        def diff(left,right):
            return compare.difference('A',compare.Boundary(left,left,'rev'),
                                      compare.Boundary(right,right,'rev'),'screen',load)
        self.assertEqual(diff('then','now'),dict(gained=0,lost=0,areas=[],paths=[]))
        result=diff('now','shift')
        self.assertGreater(result['gained'],0)
        self.assertLess(result['gained'],.000001)
        self.assertEqual(len(result['areas']),1)
        self.assertEqual(result['lost'],0)

    def test_enclave_transfer_and_inactive_side(self):
        outer=[(10,40),(11,40),(11,41),(10,41),(10,40)]
        hole=[(10.1,40.1),(10.2,40.1),(10.2,40.2),(10.1,40.2),(10.1,40.1)]
        def load(rev,owner,day):return [outer,hole] if day=='land' else [hole]
        land=compare.Boundary('country','land','rev')
        inside=compare.Boundary('district','inside','rev')
        born=compare.difference('A',None,land,'screen',load)
        self.assertEqual(len(born['areas'][0][1]),2)
        self.assertEqual(born['lost'],0)
        swapped=compare.difference('A',land,inside,'screen',load)
        self.assertEqual(swapped['lost'],born['gained'])
        self.assertGreater(swapped['gained'],0)
        self.assertEqual([kind for kind,_ in swapped['areas']],[0,1])


if __name__ == '__main__':
    unittest.main()
