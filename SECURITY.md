# Política de segurança

## Comunicar uma vulnerabilidade

O repositório é privado: quem tem acesso pode abrir uma *issue*, com a versão, os passos para reproduzir e o impacto. Só a versão mais recente recebe correções.

Antes de enviar registos ou diagnósticos, confirme que não contêm dados pessoais. A integração mascara-os, mas outros componentes do Home Assistant podem não o fazer.

> Se o repositório passar a público, as vulnerabilidades devem deixar de ser comunicadas em *issues*: ative *Private vulnerability reporting* nas definições de segurança do GitHub.

## Boas práticas de utilização

1. **Use uma conta BYD só para o Home Assistant** e partilhe o carro com ela na app, com as permissões estritamente necessárias. Se a instalação for comprometida, basta retirar a partilha.
2. **Use uma palavra-passe única.** A BYD só considera os primeiros 21 caracteres; escolha uma aleatória com exatamente esse comprimento.
3. **Mude o PIN de controlo** de seis em seis meses, e de imediato quando alguém com acesso ao Home Assistant deixar de o dever ter, quando perder um telemóvel com a app ou quando partilhar uma cópia de segurança. Mude-o na app da BYD e depois em *Reconfigurar*, na integração.
4. **Mantenha ligado o pedido de PIN** para destrancar e abrir janelas.
5. **Não exponha o Home Assistant diretamente à Internet** sem HTTPS e autenticação em dois passos.
6. **Trate as cópias de segurança como credenciais** e cifre-as.

## O que a integração garante

As referências são ao OWASP Top 10 de 2021.

| Risco | Medida |
|---|---|
| Interceção (OWASP A02, A05) | HTTPS e MQTT com TLS, com certificado e nome do servidor sempre validados. Não existe opção para desligar a validação. São recusados redirecionamentos, servidores fora de `byd.auto` e brokers indicados por endereço IP. |
| Dados maliciosos (A03, A08) | Todo o JSON tem limites de tamanho e profundidade, e cada campo é validado por tipo e intervalo. Um valor implausível passa a «desconhecido». Não há `eval`, `exec`, `pickle` nem execução de comandos. |
| Fuga de dados nos registos (A09) | Palavra-passe, PIN, *tokens*, VIN, e-mail e coordenadas são substituídos por `***REDACTED***` em todos os registos, erros e diagnósticos da integração. Os identificadores das entidades usam um *hash* do VIN. |
| Abertura indevida do carro (A01, A07) | Destrancar e abrir janelas exige o PIN, comparado localmente em tempo constante, com bloqueio de 5 minutos após 5 erros. Antes de cada um destes comandos o PIN é também confirmado junto da BYD; se a confirmação falhar, por que motivo for, nada é enviado. |
| Bloqueio do controlo remoto pela BYD | Um PIN recusado nunca é reenviado. Um PIN mal introduzido no Home Assistant nunca chega à BYD. |
| Comando repetido | Um comando já entregue ao carro nunca é reenviado automaticamente. |
| Dependências vulneráveis (A06) | A integração não instala pacotes. Bandit e Ruff correm a cada *push*, e o Dependabot vigia as ferramentas. As *actions* estão fixadas por *hash*. |

## O que não pode garantir

- **As credenciais ficam em claro no disco.** O Home Assistant guarda-as em `.storage/core.config_entries`, como faz com todas as integrações. Quem ler esse ficheiro, ou uma cópia de segurança sem cifra, tem acesso ao carro.
- **A criptografia do protocolo é da BYD e é fraca** (MD5, SHA-1, AES com IV nulo, chaves conhecidas). É usada apenas para falar com os servidores. A confidencialidade depende do TLS.
- **O PIN pode ficar nos rastos (*traces*) de uma automatização**, mesmo vindo de `!secret`. Só os administradores os veem; use `trace: stored_traces: 0` nessas automatizações.
- **O próprio Home Assistant regista a posição** no histórico, porque é o estado de uma entidade. Desligue o seguimento nas opções ou exclua a entidade do `recorder`.
- **Quem administra o Home Assistant pode desligar o pedido de PIN** nas opções da integração.
