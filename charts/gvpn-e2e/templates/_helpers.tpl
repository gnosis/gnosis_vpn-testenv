{{/* Labels of every scenario */}}
{{- define "gvpn-e2e.labels" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}
