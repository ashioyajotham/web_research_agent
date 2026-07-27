import json, sys

with open('benchmarks/browsecomp_results_20260727_193921.json', encoding='utf-8') as f:
    data = json.load(f)

passes = [r for r in data['results'] if r['verdict']['correct']]
fails  = [r for r in data['results'] if not r['verdict']['correct']]
gave_up = [r for r in data['results'] if r.get('agent_gave_up')]

score = data['score']
pct = data['score_pct']
avg_t = data['avg_elapsed_s']

print(f"Total: {score}  ({pct}%)")
print(f"Avg time: {avg_t}s per question")
print(f"Gave up: {len(gave_up)}/50")
print()

print("--- PASSES ---")
for r in passes:
    q = r['problem'][:90] + '...'
    ans = r['agent_answer'][:120]
    reasoning = r['verdict']['reasoning'][:150]
    print(f"[{r['id']}] {r['elapsed_s']}s, {r['n_steps']} steps")
    print(f"  Q(enc): {q}")
    print(f"  A: {ans}")
    print(f"  Judge: {reasoning}")
    print()

print()
print("--- TIME DISTRIBUTION ---")
times = [(r['id'], r['elapsed_s'], r['n_steps']) for r in data['results']]
times.sort(key=lambda x: x[1], reverse=True)
for rid, t, steps in times[:10]:
    correct = any(r['id'] == rid and r['verdict']['correct'] for r in data['results'])
    flag = 'PASS' if correct else 'fail'
    print(f"  [{flag}] {rid}: {t}s, {steps} steps")
