#!/usr/bin/env python3
"""Compare local, OpenRouter Decisions and existing LLM intent classification."""
from __future__ import annotations
import argparse, json, os, sys, time
from collections import Counter, defaultdict
from pathlib import Path
from dotenv import load_dotenv
BACKEND=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(BACKEND)); load_dotenv(BACKEND/'.env')
from services.ai.agent import classify_message_fast, classify_message
from services.ai.decision_engine import classify_intent
from services.ai.conversation_state import is_ambiguous_followup
from services.ai.provider import get_provider
VALID={'chat','off_topic','order','modify_order','cancel_order','menu_search','restaurant_info','recommendation','feedback'}
class Capture:
 def __init__(self):
  import requests
  self.requests=requests; self.body=None
 def post(self,*a,**kw):
  r=self.requests.post(*a,**kw)
  try:self.body=r.json()
  except Exception:self.body=None
  return r
def summarize(name,rows):
 def stats(items):
  actionable=[x for x in items if x["expected"] in VALID]
  predicted=[x for x in actionable if x["actual"] in VALID]
  correct=[x for x in predicted if x["actual"]==x["expected"]]
  expected_abstain=[x for x in items if x["expected"]=="llm_required"]
  correct_abstain=sum(x["actual"] in (None,"llm_required") for x in expected_abstain)
  n=len(items)
  exact=(len(correct)+correct_abstain)/n if n else None
  return {"total":n,"actionable_intents":len(actionable),"correct_intent_predictions":len(correct),
          "route_accuracy_including_expected_abstentions":round(exact,4) if exact is not None else None,
          "coverage_on_actionable_intents":round(len(predicted)/len(actionable),4) if actionable else None,
          "selective_accuracy_on_classified_intents":round(len(correct)/len(predicted),4) if predicted else None,
          "expected_abstention_cases":len(expected_abstain),"correct_expected_abstentions":correct_abstain}
 langs=defaultdict(list); intents=defaultdict(list); matrix=defaultdict(Counter)
 for x in rows:langs[x["language"]].append(x);intents[x["expected"]].append(x);matrix[x["expected"]][x["actual"] or "abstain"]+=1
 times=sorted(x["latency_ms"] for x in rows if isinstance(x.get("latency_ms"),(int,float)))
 calibration=[x for x in rows if isinstance(x.get("probabilities"),dict) and x.get("expected") in VALID and x.get("actual") in VALID]
 bins=[]
 for lo in (0,.2,.4,.6,.8):
  group=[]
  for x in calibration:
   probs=x["probabilities"]; top=max(probs,key=probs.get) if probs else None; conf=float(probs.get(top,0)) if top else 0
   if lo <= conf < lo+.2 or (lo==.8 and conf<=1):group.append((conf,top==x["expected"]))
  if group:bins.append({"range":f"{lo:.1f}-{lo+.2:.1f}","count":len(group),"mean_confidence":round(sum(z[0] for z in group)/len(group),4),"accuracy":round(sum(z[1] for z in group)/len(group),4)})
 ece=(sum(g["count"]*abs(g["mean_confidence"]-g["accuracy"]) for g in bins)/len(calibration)) if calibration else None
 brier=None
 if calibration:
  scores=[]
  for x in calibration:
   probs=x["probabilities"];scores.append(sum((float(probs.get(label,0))-(1.0 if label==x["expected"] else 0.0))**2 for label in VALID))
  brier=round(sum(scores)/len(scores),4)
 return {"method":name,**stats(rows),"abstentions":sum(x["actual"] is None for x in rows),"skipped":sum(x["actual"]=="skipped" for x in rows),
         "confidence_calibration":({"sample_count":len(calibration),"expected_calibration_error_5_bins":round(ece,4) if ece is not None else None,"multiclass_brier_score":brier,"bins":bins} if calibration else None),
         "latency_ms":({"mean":round(sum(times)/len(times),1),"p50":times[len(times)//2],"p95":times[min(len(times)-1,int(len(times)*.95))]} if times else None),
         "by_language":{k:stats(v) for k,v in sorted(langs.items())},"by_intent":{k:stats(v) for k,v in sorted(intents.items())},
         "confusion_matrix":{k:dict(v) for k,v in sorted(matrix.items())}}

def main():
 p=argparse.ArgumentParser();p.add_argument('--dataset',default=str(BACKEND/'evaluation/intent_dataset_v1.json'));p.add_argument('--output',default=str(BACKEND/'evaluation/intent_routing_benchmark_latest.json'));p.add_argument('--max-length',type=int,default=1000);p.add_argument('--skip-llm',action='store_true');a=p.parse_args()
 data=json.loads(Path(a.dataset).read_text());cases=data['cases']; provider=None if a.skip_llm else get_provider()
 results={'deterministic':[],'perplexity_decisions':[],'existing_llm':[]};costs=[]
 for i,c in enumerate(cases,1):
  msg=str(c.get('message','')); base={'id':c['id'],'language':c.get('language','unspecified'),'expected':c['expected']}
  guarded=is_ambiguous_followup(msg)
  t=time.perf_counter(); fast=None if guarded else classify_message_fast(msg); results['deterministic'].append({**base,'actual':fast if fast in VALID else None,'context_guarded':guarded,'latency_ms':round((time.perf_counter()-t)*1000,2)})
  if not msg.strip() or len(msg)>a.max_length:
   results['perplexity_decisions'].append({**base,'actual':'skipped','latency_ms':None,'reason':'blank_or_over_length'});results['existing_llm'].append({**base,'actual':'skipped','latency_ms':None,'reason':'blank_or_over_length'});continue
  cap=Capture();t=time.perf_counter();err=None
  if guarded:
   d=None; body={}; reason='context_guard'
  else:
   try:d=classify_intent(msg,session=cap);reason=None
   except Exception as e:d=None;err=type(e).__name__;reason=None
   body=cap.body or {}
  dm=round((time.perf_counter()-t)*1000,2);ans=(body.get('answers') or {}).get('intent') or {}
  results['perplexity_decisions'].append({**base,'actual':d if d in VALID else None,'context_guarded':guarded,'reason':reason,'latency_ms':dm,'confidence':ans.get('confidence'),'probabilities':ans.get('probabilities'),'error_type':err})
  if any(k in body for k in ('usage','cost','total_cost')):costs.append({'case_id':c['id'],'usage':body.get('usage'),'cost':body.get('cost',body.get('total_cost'))})
  if a.skip_llm:results['existing_llm'].append({**base,'actual':'skipped','latency_ms':None,'reason':'disabled_by_flag'})
  elif guarded:results['existing_llm'].append({**base,'actual':None,'context_guarded':True,'latency_ms':0.0,'reason':'context_guard'})
  else:
   t=time.perf_counter()
   try:v=classify_message(provider,msg);err=None
   except Exception as e:v=None;err=type(e).__name__
   results['existing_llm'].append({**base,'actual':v if v in VALID else None,'context_guarded':False,'latency_ms':round((time.perf_counter()-t)*1000,2),'error_type':err})
  if i%10==0:print(f'Processed {i}/{len(cases)}',flush=True)
 report={'dataset':data.get('dataset'),'dataset_version':data.get('version'),'case_count':len(cases),'external_max_message_length':a.max_length,'external_skips':sum(not(str(c.get('message','')).strip() and len(str(c.get('message','')))<=a.max_length) for c in cases),'provider':{'llm':getattr(provider,'provider_name',None) if provider else None,'llm_model':getattr(provider,'model',None) if provider else None,'decision_model':os.getenv('OPENROUTER_DECISION_MODEL'),'decision_enabled':os.getenv('DECISION_ENGINE_ENABLED')},'cost_note':'Only cost/usage values explicitly returned by provider are included; no unreported costs are estimated.','decision_cost_samples':costs,'decision_reported_cost_total':round(sum(float(x.get('usage',{}).get('cost',0) or 0) for x in costs),8),'summary':{k:summarize(k,v) for k,v in results.items()},'case_results':results}
 out=Path(a.output);out.parent.mkdir(parents=True,exist_ok=True);out.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
 print(json.dumps({'report':str(out),'case_count':len(cases),'summary':report['summary'],'decision_cost_samples':len(costs)},ensure_ascii=False,indent=2))
if __name__=='__main__':main()
