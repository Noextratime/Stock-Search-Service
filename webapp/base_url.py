"""공개 배포 시 사용할 서비스 기본 URL — 환경변수로 오버라이드 가능.

왜 필요한가: 원래 운영자 개인 도메인(예: https://your-domain.example)이
google_oauth.py의 REDIRECT_URI, main.py의 security.txt 안내/비밀번호 재설정
링크에 하드코딩되어 있었다. 공개 배포판을 받는 사람은 각자 다른 도메인(또는
로컬 개발 중이라면 도메인 자체가 없는 상태)을 쓰므로, 이 값을 코드에 박아두는
대신 APP_BASE_URL 환경변수로 읽고 미설정 시 로컬 개발 기본값
(http://localhost:8000)을 쓴다. 이 프로젝트는 의도적으로 별도 설정 프레임워크가
없으므로, 새 프레임워크를 들이는 대신 이 작은 헬퍼 하나만 둔다.
"""
import os


def get_base_url() -> str:
    """APP_BASE_URL이 설정되어 있으면 그 값(끝의 '/' 제거), 없으면
    http://localhost:8000."""
    return os.environ.get("APP_BASE_URL", "http://localhost:8000").rstrip("/")
