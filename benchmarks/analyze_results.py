import json, base64

with open('benchmarks/browsecomp_results_20260727_193921.json', encoding='utf-8') as f:
    data = json.load(f)

passes = [r for r in data['results'] if r['verdict']['correct']]
fails  = [r for r in data['results'] if not r['verdict']['correct']]
errors = [r for r in data['results'] if r.get('agent_gave_up')]

print(f"=== BENCHMARK SUMMARY ===")
print(f"Score: {data['score']} ({data['score_pct']}%)")
print(f"Avg time/question: {data['avg_elapsed_s']}s")
print(f"Gave up (hit max-iter with no answer): {len(errors)}")
print(f"Answered but wrong: {len(fails) - len(errors)}")
print()

print("=== THE 6 PASSES (what the agent actually did) ===\n")
for i, r in enumerate(passes, 1):
    # Try to decode the encrypted question
    try:
        enc = r['problem']
        decoded_q = base64.b64decode(enc + '==').decode('utf-8', errors='replace')[:200]
    except:
        decoded_q = "[could not decode]"

    correct_ans_decoded = "?"
    try:
        correct_ans_decoded = base64.b64decode(r['correct_answer'] + '==').decode('utf-8', errors='replace')
    except:
        correct_ans_decoded = r['correct_answer']

    print(f"--- PASS #{i}: [{r['id']}] ---")
    print(f"Encrypted question (first 80 chars): {r['problem'][:80]}...")
    print(f"Agent answer: {r['agent_answer'][:200]}")
    print(f"Reference answer (raw): {r['correct_answer']}")
    print(f"Reference answer (base64 decoded attempt): {correct_ans_decoded[:80]}")
    print(f"Time: {r['elapsed_s']}s | Steps: {r['n_steps']}")
    print(f"Judge: {r['verdict']['reasoning'][:200]}")
    print()

print("=== FAIL PATTERNS ===")
gave_up = [r for r in fails if r.get('agent_gave_up')]
no_answer = [r for r in fails if not r.get('agent_gave_up') and r['verdict']['extracted_answer'] in ('None', '', None)]
wrong_answer = [r for r in fails if not r.get('agent_gave_up') and r['verdict']['extracted_answer'] not in ('None', '', None)]

print(f"1. Agent gave up (max iterations, no answer): {len(gave_up)}")
print(f"2. Agent ran but returned None/no answer: {len(no_answer)}")
print(f"3. Agent returned a wrong answer: {len(wrong_answer)}")
print()

print("Examples of category 3 (agent tried, got wrong answer):")
for r in wrong_answer[:5]:
    print(f"  [{r['id']}] Got: {str(r['verdict']['extracted_answer'])[:80]}")
    print(f"         Ref: {r['correct_answer'][:40]}")
