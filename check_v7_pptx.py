# Read-only. Run from the portal directory using python -B check_v7_pptx.py
from pathlib import Path
from hashlib import sha256
import sys
expected = {
    'contract_evaluation.py': '021a3ab7eb1d72d7ffc060507fc68503c5f44282b0c70e7dca41b3b9839e0e26',
    'contract_evaluation_ai/__init__.py': 'c0b877cb112e7b5b106e21c7fea376536bb5012cf5af3f269619784b634bde63',
    'contract_evaluation_ai/__main__.py': '5e67d946d30d80dcf5bb61ad197b4b64471ff50ce751d4e523825417b917b552',
    'contract_evaluation_ai/aggregation.py': '968b157024eff9805900693fe7b3072a21a023c1a6baa8cf05c9207819acf9c8',
    'contract_evaluation_ai/api_capacity.py': '2aef9636e03ee2d289f069abe492e58c4e91eb567c0436e0dd804abf8e8851d1',
    'contract_evaluation_ai/applicability.py': '9a2884a7a131f184282b9b3498c90afdca6fe4952fbb15732cd5427d5aff8a3f',
    'contract_evaluation_ai/assessment_documents.py': 'fffbd2f532d906f9afcedc4b3c6e1042fcf339697c767ceea44582e56ea3e2fa',
    'contract_evaluation_ai/certificates.py': 'ad719085791918ae123b3a8ee0d9f49bc12a965e85dc3442516c77e66be61a1a',
    'contract_evaluation_ai/clients.py': 'a54453aa7312769b24cfeb483f8ab21a39cfe521352721e5324c8f95938ba844',
    'contract_evaluation_ai/criteria.py': '4e4815c39afe4b46538f136ffb4d985bc0ea9034191335941f66441a0729ffd6',
    'contract_evaluation_ai/cross_checks.py': '12d6bc803fcf39220b97ae56eb14a76b05d63d2112fe5a578704b50daab0c428',
    'contract_evaluation_ai/database.py': 'a72332ae0e6b1337007171009b8a6ad78156b3dff7e09b178cf3e943d8a3bc7a',
    'contract_evaluation_ai/document_extraction.py': '46eb29d40e8cfed65d4b6ec3a82b0a1c0e04b464c33673700f6e21325cca372d',
    'contract_evaluation_ai/evidence.py': '776d2f4297ec605f9069d2f153729dfb73a66c1436bb7db5af26844d435de4ef',
    'contract_evaluation_ai/evidence_extraction.py': 'dd2abad340de35f6759dbc1ae35dafa22b6d21be02bf8325a47e5e5ced5975b5',
    'contract_evaluation_ai/general_exam.py': 'fe19d1ce3de7100f108f4cb447574f9c869eba20bb356595f3c819b8e2086afb',
    'contract_evaluation_ai/guide.py': '452e3d5e4798750788b8d9160b60e5ed43bff725f600207caf55d8b0876c63d5',
    'contract_evaluation_ai/item_plan.py': '6a38f5f5ee8ecbf18927d56e0c6403c6f2fc3f45e071c3d59c583c8d21a3ee27',
    'contract_evaluation_ai/key_fields.py': '7e09174ad25df04233809d09a3e9e395a0a4faf99606970a5feb5c2e8c24131d',
    'contract_evaluation_ai/manual.py': 'f0d620ca22c357d851bd21d636c82610489bc60391b3f044ece5f908f59db491',
    'contract_evaluation_ai/montage.py': '35d03a87a9e5ea768da265072b1f5aa2b592a33bfd5d764857c2357a4ae5b9dc',
    'contract_evaluation_ai/new_hire.py': 'caba78f0d4f2b0d90835713fe754ca126fc9dd848350bf768460d5d3cf3f411b',
    'contract_evaluation_ai/office_evidence.py': '9b9df71b3ed6a4f0cd05ee4200d16782ccde59552e0e1bd54a9ee3f6db3a9da3',
    'contract_evaluation_ai/packets.py': '8b24b0cdad16a619a5219cfde28b2b6e5f163040fdf10d7d98f564b39a2ca8f3',
    'contract_evaluation_ai/pdf_render.py': '630aad1891c35d00a93f6aac34368d7f34a4d50cc43abd34bd6f80432b4cdb15',
    'contract_evaluation_ai/pending_uploads.py': '29fe3d8b37f16441e0f87b8b819a304094f4073212adedd6bfe1042ebaece965',
    'contract_evaluation_ai/pipeline.py': '9d1e1f1c073e6c5024a54cc280d3f8f77a7cadf46b16b6c111a42540f6fe3d3a',
    'contract_evaluation_ai/quick_checks.py': 'fd09d96132e54c5e8710d74c99bd2e34ff0ea552d79c93e178612f2400c21f66',
    'contract_evaluation_ai/render_slides.cjs': '21f2bc594f648bb658fd711f54f9e934b5703693ae515f93ce929b1afed96aa9',
    'contract_evaluation_ai/risk_facts.py': 'a26f12f1b69de71586384407f61b51efaa847820735aa3011c08c690c141b77f',
    'contract_evaluation_ai/risk_score.py': '6d9bb7d95fa482afc760e9baa60fdd88e46f371a32296c76e694ebf7fb1cb2dd',
    'contract_evaluation_ai/routing.py': 'ee1ea71c59f1c24bbcd3638cfaf1be2a2bfbd4f4f04ed9ded5fb24efd22b8d48',
    'contract_evaluation_ai/run_notifications.py': 'bf186784570e70e0152b35e0b9256c1ee19e46f695aa23028beda709bbf79fcb',
    'contract_evaluation_ai/run_store.py': '701b36afdc8eaf8b5e7e33464e87758a533f773e3fdf92ed6631d0037d3d8c10',
    'contract_evaluation_ai/settings.py': '81d7b8742ed5ba4d6369549f8a57aac24faba90bdc92e9156cee1977767705f4',
    'contract_evaluation_ai/timing.py': '68b55758fcb7abde2512d041c7abd822effb7b204532c2a0e1e5d75f1124ce44',
    'contract_evaluation_ai/windows_render.py': 'f6e33247b6849980aeec6b408afcb34f0dbd9d69dae8d35fbe8faed93d6c3693',
    'contract_evaluation_ai/worker.py': '472c32c3de46cde8acf2861899e8bb668dae375d37d20a4fe8654dc1790cade1',
    'contract_evaluation_ai/worksheet.py': '40acead11be84ed83e66a6136a1c7b9ef9b00ff698ab0238b2abddb7013a1472',
    'static/css/contract-evaluation-picker.css': '56572205e1602d8c735325d0a9693b5d8e090cd14431b90589b31dfa1d1ee7af',
    'templates/contract-evaluation-register.html': 'ed64aa1c9aacffde8cc24cb485ca53471c7d173d532aa27878da3f8419220bb8',
    'templates/includes/contract_evaluation_results.html': '5c72fb1314aaf7fd7f8449f06ed907f3c788f82f7300659251b6114c95b89b3d',
}
root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path.cwd()
if not (root / 'contract_evaluation_ai').is_dir():
    sys.exit('Run in the portal root or pass the portal directory as an argument.')
errors = 0
for name, wanted in expected.items():
    try:
        raw = (root / name).read_text(encoding='utf-8-sig').encode('utf-8')
        if sha256(raw).hexdigest() == wanted:
            continue
        label = 'DIFFERENT'
    except FileNotFoundError:
        label = 'MISSING'
    except (OSError, UnicodeError) as exc:
        label = type(exc).__name__
    errors += 1
    print(label, name)
print('v7 + PPTX:', len(expected)-errors, '/', len(expected), 'match')
sys.exit(1 if errors else 0)
