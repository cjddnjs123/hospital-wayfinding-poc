---
status: READY
risk: MEDIUM
issue: FIT-848
target_repository: cjddnjs123/hospital-wayfinding-poc
target_ref: main
reviewed_base_sha: f9c74d619d3bc46cfd6d722ba1eb877ab7e43788
canonical_gpt_sha: fb568aa45aa98084d1f2e5bd457351d822a9e873
scope_paths:
  - .github/workflows/pages.yml
  - scripts/prepare-pages.py
activation: HOLD
---

# FIT-848 Hospital Pages 자체 실행기 전환 소스 계획

## 목표와 현재 범위

현재 공개 사이트의 URL과 파일을 보존하면서, legacy Pages가 만드는 hosted 실행을 자체 Linux 실행기 기반의 명시적인 배포 경로로 옮길 수 있는 소스를 준비한다. 이번 실행 범위는 실제 tracked 계획 선행 commit, 승인된 코드2파일 commit, 검토 가능한 Draft PR까지다. 운영 전환의 완료와 source-only PR 완료를 구분한다.

main은 f9c74d619d3bc46cfd6d722ba1eb877ab7e43788, 실제 tree는 5167e3ba3d3f58cb6a0e01401223e9d817b3001b이다. 관측한 Pages는 legacy/main /이며 공개 주소는 https://cjddnjs123.github.io/hospital-wayfinding-poc/ 이다. 등록된 repository runner는0개다. 따라서 main merge, runner 등록·등록 자격 발급, Pages 설정, 공개 배포는 HOLD다. 이전 관측을 활성화 직전 현재 상태로 간주하지 않는다.

## 원본·실행 경로

제품 AGENTS blob09dfbf58c22c726d3c1b1a806105e22b1923c1b9와 README blob262a04abedb102c1767ceb290e4b564dfe5be72e를 따른다. 현재 전체 tree53개에 별도 .githooks/.husky, package manifest, 제품 native commit/pre-push 계약, .github/stage-gate.json은 없다. .cursor/boot-gate와 .claude 설정은 공통 boot 최신성·요청 단계·화면 승인 gate이며 그 사본은 수정하지 않는다.

gpt fb568aa45aa98084d1f2e5bd457351d822a9e873의 boot blobac5bad18c274d9f8849380a964cfadf113d283b5와 ROUTER blob0428ecd6a44c5d04554e0c497fae4e30faf6df59를 실제 읽었다. 현재 중앙 planning·finalization·runner 정책에 따라 계획을 먼저 고정한다. 기존 scratch proposal/fixture 검토는 제품 tracked 계획 commit을 대신했다고 주장하지 않는다.

GitHub 공식 connector로 새 전용 feature를 정확한 base에서 생성하고, 이 계획만 먼저 commit한다. 독립 review가 PASS한 READY 계획을 먼저 readback/freeze한 뒤 코드2파일을 한 commit으로 만들고 expected_sha를 둔 정상 fast-forward ref update를 사용한다. 기존 main이나 사용자 branch를 이동시키지 않는다. 이 경로는 제품 native hook을 생략하는 수단으로 사용하지 않는다.

## 문제와 핵심 결정

legacy Pages 실행은 저장소에 workflow 파일이 없어도 플랫폼 hosted 경로를 만들 수 있다. 단순히 hosted selector를 바꾸는 수정으로 해결할 수 없으므로 명시적인 source workflow와 공개 artifact 포장을 준비한다.

1. workflow는 main push와 수동 main만 허용한다. PR·fork·feature push에는 실행하지 않는다. 따라서 source Draft의 게시가 현재 runner0 상태에서 실행을 생성하지 않는다.
2. build/deploy 모두 [self-hosted, Linux, X64], 각10분 상한이다. 이 selector는 필요한 capability이며 현재 등록 실체를 뜻하지 않는다. github-pages 단일 concurrency group의 cancel-in-progress는 false다.
3. exact github.sha checkout과 clean tracked source를 검증하고, build의 고유 artifact output을 deploy에 전달한다. contents는 read, Pages write/OIDC는 deploy job에만 둔다. 기존 github-pages 환경 보호를 유지한다.

공개 파일 포장은 Git 추적 allowlist9개 root 파일 및 assets/external 하위만 포함한다. .env·AGENTS·AI 제어 파일·계획·scripts는 제외하며 .nojekyll·CREDITS·vendor LICENSE는 보존한다. Symlink·gitlink·unmerged entry는 거부한다. tar 항목은 regular file, uid/gid/mtime0이다. 서비스 HTML/CSS/JS·AR 동작·vendor 바이트·HTTP 경로는 수정하지 않는다.

공식 upload-pages-artifact v4의 hidden-file 기본 제외로 .nojekyll을 잃지 않도록 공식 artifact 형식의 tar를 만들고 공식 upload-artifact와 deploy-pages를 사용한다. 고정 refs는 checkout v6.1.0 d23441a48e516b6c34aea4fa41551a30e30af803, upload-artifact v7.0.1 043fb46d1a93c77aae656e7c1c64a875d1fc6a0a, deploy-pages v4.0.5 d6db90164ac5ed86f2b6aed7e0febac5b3c0c03e다. 실제 활성화 전 지원 runner/runtime를 재대조한다.

## 실제 변경 파일과 보존

- 이 계획: docs/planning/2026-12-01-fit848-pages-self-hosted.md
- 신규 .github/workflows/pages.yml
- 신규 scripts/prepare-pages.py

계획 외 코드2파일의 검토된 SHA256은 각각 9f96e3b98f909e2e1996f1b20bc8e53ff492db71a30aa50c33bdfae069699d8d, 47b88dde6e93ef4c57ece5b45c79482c2974f83a1352e421178d335c427898b1이다. 기존 파일·runner·환경 규칙·Pages 설정·공개 사이트는 이 소스 준비에서 변경하지 않는다.

## 검증 근거와 합격 기준

기존 승인된 proposal에 대해 정상 포장/제어 파일 제외, tracked dirty 거부, 잘못된 SHA 거부, symlink 거부, hardlink 내용의 regular file 보존, 필수 entry 누락 거부의6개 반례를 통과했다. YAML 구조, source runner 정책, patch apply check도 통과했다.

2026-12-01 00:22:56UTC에 실제 current main의 독립 checkout으로 검토 packager를 실행했다. 공개38개 파일 총44,534,100 bytes를 각 Git blob bytes와 모두 비교해 동일했다. tar44,564,480 bytes의 SHA256은 f48d73e2fe588cc767a1b5c8e8a769d2299ea107e1b4a6b0d9cd3322c3129c97이다. .nojekyll·CREDITS·vendor LICENSE 보존과 제어 파일 제외를 확인했다. 실제 runner/업로드/Pages 응답/기기 AR 검증으로 확대하지 않는다.

Source-only 완료는 다음 모두다. 실제 READY 계획 commit이 코드 commit의 부모이고, PR base-to-head 변경은 위3파일뿐이며 두 코드의 SHA256이 검토안과 동일하고, Draft PR의 head/base가 정확하며, main 변화·새 Actions 실행·Pages 변경이 없다. 중앙 단계 검사 등록 여부를 현재 실제 원본으로 확인하고, 별도 가짜 승인 댓글·영수증·진입 블록을 만들지 않는다. Repo가 단계 검사 미등록이면 NOT_APPLICABLE 사실과 tracked 계획 근거를 PR에 쓴다.

## 운영 전환의 별도 선행 조건

현재 source-only 단계에서 실행하지 않는 순서다.

1. current main·Pages·github-pages 보호·runner inventory와 기존 장비의 Linux x64, runner/Node24/Python3/Git/네트워크 능력을 실제 재확인한다.
2. 현재 공개 deployment identity와 핵심 URL·asset byte/hash를 보존한다. 새 runner 등록 자격이나 공유 실행기 변경은 구체 승인 범위 밖이면 실행하지 않는다.
3. 등록된 자체 실행기와 운영 전환 권한이 모두 충족된 뒤 Pages build_type을 workflow로 바꾸고 GET readback한다. legacy 상태에서 main에 먼저 병합하지 않는다.
4. exact 승인 source를 정상 merge하고 그 merge SHA의 self-hosted build/deploy2개, artifact와 deployment identity, 동일 HTTPS URL·핵심 공개 bytes/라이선스를 실제 확인한다.
5. 새 hosted run0과 Pages workflow 상태를 확인한다. 이 조건 전에는 실제 전환 완료가 아니다.

## 실패·복구·중단

외부 호출 결과 UNKNOWN이면 현재 ref/commit/PR를 먼저 읽고 같은 쓰기를 반복하지 않는다. expected head/base가 달라지면 변화를 분류해 관련 근거를 갱신한다. source-only 단계에서 main과 공개 환경이 바뀌면 범위를 벗어난 것으로 중지한다. source 수정이 필요하면 새 검토·정상 후속 commit을 사용하고 force/reset/history rewrite는 하지 않는다.

기존 공개 배포와 복구 가능한 artifact를 보존한다. 활성화 실패 때 hosted fallback이나 legacy 자동 복귀를 임의 실행하지 않는다. 실제 운영 rollback 경로와 권한을 먼저 정한 뒤 전환한다.

## 승인·review

사용자의 기존 구현 및 재검증 요청과 FIT-848 parent가 허용한 source-only Draft 준비 범위를 따른다. 이 문서의 독립 검토 및 READY 전환은 실제 완료한 뒤 기록하며 운영 전제 HOLD는 유지한다.
