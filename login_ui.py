import requests
import streamlit as st
from msal import ConfidentialClientApplication

from config import settings


def initialize_app():
    client_id = settings.sso_config.client_id
    tenant_id = settings.sso_config.tenant_id
    client_secret = settings.sso_config.client_secret
    authority_url = f"https://login.microsoftonline.com/{tenant_id}"
    return ConfidentialClientApplication(client_id, authority=authority_url, client_credential=client_secret)


def acquire_access_token(app, code, scopes, redirect_uri):
    return app.acquire_token_by_authorization_code(code, scopes=scopes, redirect_uri=redirect_uri)


def fetch_user_data(access_token):
    headers = {"Authorization": f"Bearer {access_token}"}
    graph_api_endpoint = "https://graph.microsoft.com/v1.0/me"
    response = requests.get(graph_api_endpoint, headers=headers)
    return response.json()


def authentication_process(app):
    scopes = ["User.Read"]
    redirect_uri = settings.sso_config.redirect_uri
    auth_url = app.get_authorization_request_url(scopes, redirect_uri=redirect_uri)
    st.link_button(label="Entrar com Microsoft", url=auth_url, width="stretch", type='primary')
    if 'code' in st.query_params:
        st.session_state["auth_code"] = st.query_params['code']
        token_result = acquire_access_token(app, st.session_state.auth_code, scopes, redirect_uri)
        if "access_token" in token_result:
            user_data = fetch_user_data(token_result["access_token"])
            return user_data
        else:
            st.error("Failed to acquire token. Please check your input and try again.")


def login_ui():
    app = initialize_app()
    user_data = authentication_process(app)
    if user_data and '@peers.com.br' in user_data['mail']:
        st.write("Welcome, ", user_data.get("displayName"))
        st.session_state["authenticated"] = True
        st.session_state["user_name"] = user_data.get("displayName")
        st.session_state["user_email"] = user_data.get("mail")
        st.rerun()
