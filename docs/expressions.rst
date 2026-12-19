====================
Expression Functions
====================

.. contents::
   :local:
   :depth: 1

TOSCA functions and other stand-alone functions
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Stand-alone functions don't need to be wrapped in an "eval".

  ============================  ========================================================
  Key                           Value
  ============================  ========================================================
  :std:ref:`concat`             ``[ string* ]``
  :std:ref:`get_artifact`       ``[ template_name, artifact_name]``
  `get_attribute`               ``[ template_name, req_or_cap_name?, property_name, index_or_key* ]``
  :std:ref:`get_env`            :regexp:`name | [ name, default? ]`
  :std:ref:`get_input`          :regexp:`name | [ name, default? ]`
  :std:ref:`get_nodes_of_type`  ``type_name``
  `get_property`                ``[ template_name, req_or_cap_name?, property_name, index_or_key* ]``
  :std:ref:`has_env`            ``name``
  `q`                           ``any``
  :std:ref:`token`               ``[ string, token, index]``
  ============================  ========================================================

concat
^^^^^^

  The concat function is used to concatenate two or more string values. See :tosca_spec:`concat <_Toc454458585>`.
  ``concat`` can optionally take a ``sep`` keyword argument the specifies as a string the separator to use when joining the list.

get_artifact
^^^^^^^^^^^^

  The ``get_artifact`` function returns the location of the referenced artifact.
  The location depends on the type of artifact. If the artifact is a Docker container image, return the image name in the form of
  "registry/repository/name:tag" or "registry/repository/name@sha256:digest".
  If it is a file, return a local file path that is resolvable while unfurl is running.
  In this case, calling get_artifact may have the side effect of downloading the file or cloning a git repository.

  The first argument is either a string or a instance reference (from an `eval expression <eval expressions>`).

  If it is a string it should be the name of a node template or one of ``ANON``, ``SELF``, ``SOURCE``, ``TARGET``, ``HOST``.
  If no node template is found return ``null``.

  ``ANON`` is like ``SELF`` but if the artifact is not found on current node template it will create an artifact using name in that second argument as its ``file``.
  This is the same logic used to find an artifact when it is referenced in an operation's implementation.

  The second argument is the name of the artifact associated with the node template referenced by the first argument;
  Alternatively, if the first argument was ``ANON``, the second argument may be a dictionary with ``name`` and ``repository`` keys.
  If the instance is an artifact this argument should be omitted or null, otherwise if the artifact is not found return ``null``.

  See also the :tosca_spec:`TOSCA get_artifact spec <_Toc50125538>` (but note that ``location`` and ``remove`` arguments are not currently supported).

  Container images can use ``with_digest`` in a `select<eval keys>` clause to resolve to the image reference an immutable digest. For example:

  .. code-block:: YAML

      eval:
        get_artifact: [null, ghcr.io/onecommons/unfurl:v1.1.0]
      select: with_digest

  Evaluates to ``ghcr.io/onecommons/unfurl@sha256:acd6c243b16145778f8ed96b7b3b7d26b211664114b1e8dbc5537902cc456afc``

  If image registry requires credentials to retrieve the digest, the registry has to be declared as a TOSCA `repository` with credentials and the artifact's ``repository`` key set to its name.
  Alternatively, if the node template referenced in the first argument is of type ``unfurl.nodes.Repository``, those credentials will be used.
  In both cases, the resolved image name will include the hostname of the referenced registry, the hostname of the registry does not need to be in the declared name.

get_attribute
^^^^^^^^^^^^^

  The get_attribute function is used to retrieve the values of named attributes declared by the referenced node or relationship template name.
  See :tosca_spec:`TOSCA Attribute Functions <_Toc50125522>`.

get_env
^^^^^^^

  Returns the value of the given environment variable name.
  If NAME is not present in the environment, return the given default value if supplied or return None.

  e.g. {get_env: NAME} or {get_env: [NAME, default]}

  If the value of its argument is empty (e.g. [] or null), return the entire dictionary.

.. _get_input:

get_input
^^^^^^^^^

  The get_input function is used to retrieve the values of properties declared within the inputs section of a TOSCA Service Template.
  See :tosca_spec:`TOSCA Property Functions <_Toc50125513>`

  If a default argument is not supplied and the input is missing, a validation error is raised.

get_nodes_of_type
^^^^^^^^^^^^^^^^^

  The get_nodes_of_type function can be used to retrieve a list of all known instances of nodes of the declared Node Type.

get_property
^^^^^^^^^^^^

  The get_property function is used to retrieve property values between modelable entities defined in the same service template.
  See :tosca_spec:`TOSCA Property Functions <_Toc26969456>`

has_env
^^^^^^^

  The ``has_env`` function returns a boolean indicating whether the given variable is found in the current environment.

q
^

  Quote the given value without evaluating it.
  For example:

  .. code-block:: YAML

      q:
        eval:
           this will not be evaluated

  Will evaluate to:

  .. code-block:: YAML

    eval:
       this will not be evaluated

  without any further evaluation.

token
^^^^^

  The token function is used on a string to parse out (tokenize) substrings separated by one or more token characters within a larger string.

Expression Functions
~~~~~~~~~~~~~~~~~~~~

  ================================ ==================================================
  Key                              Value
  ================================ ==================================================
  :std:ref:`abspath`               path | [path, location, mkdir?]
  :std:ref:`add`                   [a, b]
  `and`                            [test+]
  `div`                            [a, b]
  `eq`                             [a, b]
  :std:ref:`escape_chars`          string or map or list
  `external <external_func>`       name
  `file`                           (see below)
  :std:ref:`find_connection`       expr
  `foreach`                        (see below)
  `ge`                             [a, b]
  :std:ref:`get_ensemble_metadata` key?
  :std:ref:`get_dir`               location | [location, mkdir?]
  `gt`                             [a, b]
  :std:ref:`inert`                 (see below)
  `is_function_defined`            function name
  `if`                             (see below)
  `le`                             [a, b]
  `lt`                             [a, b]
  `local`                          name
  :std:ref:`lookup`                (see below)
  `mod`                            [a, b]
  `mul`                            [a, b]
  `or`                             [test+]
  `ne`                             [a, b]
  `not`                            expr
  `pow`                            [a, b]
  `python`                         path#function_name | module.function_name
  :std:ref:`scalar`                string or scalar
  :std:ref:`scalar_value`          (see below)
  `secret`                         name
  :std:ref:`semver_match`          [requirement, version]
   :std:ref:`sensitive`            any
  `sub`                            [a, b]
  :std:ref:`tempfile`              (see below)
  :std:ref:`template`              contents
  :std:ref:`to_dns_label`          string or map or lists
  :std:ref:`to_env`                map
  :std:ref:`to_googlecloud_label`  string or map or list
  :std:ref:`to_kubernetes_label`   string or map or list
  :std:ref:`to_label`              string or map or list
  :std:ref:`urljoin`               [scheme, host, port?, path?, query?, fragment?]
  `validate_json`                  [contents, schema]
  ================================ ==================================================

abspath
^^^^^^^

  :path: A file path
  :location: (optional) A named folder (see :std:ref:`get_dir`)
  :mkdir: (default: false) If true, create the folder if missing.

  Get the absolute path to the given path. If ``location`` is supplied it will be
  relative to that location (see :std:ref:`get_dir`) otherwise it will be relative to the current directory.

  Also available as a jinja2 filter.

and
^^^

  Evaluates each expression in the list until an expression evaluates as false and
  returns the result of the last expression evaluated.

eq
^^

  Returns true if the two values are equal.

ne
^^

  Returns true if the two values are not equal.

gt
^^

  Returns true if the first value is greater than the second value.

ge
^^

  Returns true if the first value is greater than or equal to the second value.

lt
^^

  Returns true if the first value is less than the second value.

le
^^

  Returns true if the first value is less than or equal to the second value.

add
^^^

  Returns the sum of the two values.

mul
^^^

  Returns the product of the two values.

pow
^^^

  Returns the result of raising the first value to the power of the second value.

div
^^^

  Returns the result of dividing the first value by the second value.

mod
^^^

  Returns the remainder of dividing the first value by the second value.

sub
^^^

  Returns the result of subtracting the second value from the first value.

escape_chars
^^^^^^^^^^^^

  Replace ``find`` with ``replace`` in the given string, or in the strings of the given map or list.
  By default ``$`` is replaced with ``$$``, escaping it so Docker Compose doesn't interpolate it.
  This example evaluates to "pa$$word":

  .. code-block:: YAML

    eval:
      escape_chars: pa$word

  ========= ===============================
  Key       Value
  ========= ===============================
  find?     The string to replace (Default: "$")
  replace?  Its replacement (Default: "$$")
  ========= ===============================

  Also available as a jinja2 filter, e.g. ``{{ password | escape_chars }}`` or ``{{ value | escape_chars('%', '%%') }}``.

.. _external_func:

external
^^^^^^^^

  Return the `external instance<External ensembles>` with that matching name as an `external value <External values>`.

file
^^^^

  Read or write a file.

  .. code-block:: YAML

      # read
      eval:
        file: foo/local.config
      select: contents

      # write
      eval:
        file: path.txt.vault
        contents: "this will be saved as a vault encrypted file"
        encoding: vault
      select: path

  ========= ===============================
  Key       Value
  ========= ===============================
  file      path
  dir?      directory path
  encoding? "binary" | "vault" | "json" | "yaml" | `"env" <https://hexdocs.pm/dotenvy/dotenv-file-format.html>`_ | python_text_encoding
  contents? any
  ========= ===============================

  Optional keyword arguments:

  ``dir`` Base dir for ``file``

  ``encoding`` can be "binary", "vault", "json", "yaml", `"env" <https://hexdocs.pm/dotenvy/dotenv-file-format.html>`_ or an encoding registered with the Python codec registry

  ``contents`` If present, the contents will be written to the file, if missing the file will be read.

  The `select<eval keys>` clause can evaluate the following keys:

  =============  ========================================
  Key            Returns
  =============  ========================================
  path           Absolute path of the file
  encoding       Encoding of the file
  contents       File contents (Null if it doesn't exist)
  artifact_keys  Dict with "file" and "repository" keys
  =============  ========================================

get_ensemble_metadata
^^^^^^^^^^^^^^^^^^^^^

  Return metadata about the current ensemble and job.

  If one of the keys below if given as an argument, return its value;
  if no argument is given, return a map with all the metadata.

  ============= ===============================
  Key           Value
  ============= ===============================
  deployment    Name of the ensemble
  job           `Change Id<ChangeIds>` of the current job
  revision      Current git commit of the ensemble
  environment   Name of the current environment
  unfurlproject Name of the project
  ============= ===============================

  This example evaluates to a map of strings that conform to DNS name syntax.

  .. code-block:: YAML

        eval:
          to_dns_label:
            eval:
              get_ensemble_metadata:


find_connection
^^^^^^^^^^^^^^^

Find a relationship that can be used to connect to the given instance. See `TaskView.find_connection`.

.. code-block:: YAML

    eval:
      find_connection:
        eval: ::a_instance
      # optional: use the "relation" keyword to restrict connection to a subtype of tosca.relationships.ConnectsTo:
      relation: "tosca.relationships.RoutesTo"

foreach
^^^^^^^

Iterate over a collection and apply the expression to each item, returning a list or dictionary of results.

To return a list use this form:

.. code-block:: YAML

  eval:
    foreach: [<collection>, <expression>]

To return a dictionary, use this form:

.. code-block:: YAML

  eval: [<collection_expression>, {key: <key_expression>, value: <value_expression>}]

``foreach`` can also be used as a top level `eval key <eval keys>` with this form:

.. code-block:: YAML

  eval: <collection_expression>
  foreach: <list_expression or dictionary_expression>

In this case, the foreach expression evaluates each item returned by the primary expression.

During iteration, the following expression variables are available:

============ ===================================================================
Variable     Description
============ ===================================================================
collection   The entire collection being iterated over
index        Zero-based numeric index of the current iteration
key          The key of the current item (for dictionaries) or index (for lists)
item         The value of the current item
break        Special value that when returned will stop iteration
continue     Special value that when returned will skip to the next iteration
============ ===================================================================

**Examples:**

Multiply each item in a list:

.. code-block:: YAML

  eval:
    foreach:
      - [1, 2, 3]
      - "{{ item * 2 }}"

  # Result: [2, 4, 6]

Same example with ``foreach`` as a top-level eval key:

.. code-block:: YAML

  eval: $numbers
  foreach: "{{ item * 2 }}"
  vars:
    numbers: [1, 2, 3]

  # Result: [2, 4, 6]

Reverse the keys and values of a dictionary:

.. code-block:: YAML

  eval:
    foreach:
    - {"a": 1, "b": 2}
    - key: $item
      value: $key

  # Result: {1: "a", 2: "b"}


get_dir
^^^^^^^

  :location: a named folder
  :mkdir: (default: false) If true, create the folder if missing.

  Return an absolute path to the given named folder where ``name`` is one of:

  :ensemble: Directory that contains the current instance's ensemble
  :ensemble.secrets: The "secrets" directory for the current instance's ensemble or the nearest vault encrypted parent directory
  :src: Directory of the source file this expression appears in
  :artifacts: Directory for the current instance (committed to repository).
  :local: The "local" directory for the current instance (excluded from repository)
  :secrets: The "secrets" directory for the current instance (files written there are vault encrypted when committed to the repository)
  :tmp:   A temporary directory for the instance (removed after unfurl exits)
  :tasks: Job specific directory for the current instance (excluded from repository).
  :operation: Operation specific directory for the current instance (excluded from repository).
  :workflow: Workflow specific directory for the current instance (excluded from repository).
  :spec.src: The directory of the source file the current instance's template appears in.
  :spec.home: Directory unique to current instance's TOSCA template (committed to the spec repository).
  :spec.local: Local directory unique to current instance's TOSCA template (excluded from repository).
  :project: The root directory of the current project.
  :project.root: If the project is an `embedded project <embedded projects>` (a directory named ``.unfurl`` or ``_unfurl``) its parent directory, the otherwise the same as ``project``.
  :project.secrets: The "secrets" directory in the outermost project that is vault encrypted.
  :unfurl.home: The directory of the `home project<unfurl home>`.
  :repository.<name>: The directory of the repository with the given name.

  Otherwise look for a `repository <tosca_repositories>` with the given name and return its path or None if not found.

  Also available as a jinja2 filter.

if
^^

  ======== ===============================
  Key      Value
  ======== ===============================
  if       mapped_value
  then?    expr
  else?    expr
  ======== ===============================

  Example: this will always evaluate to "expected":

  .. code-block:: YAML

    eval:
      if:
        or:
          - not: $a
          - $a
      then: expected
      else: unexpected
    vars:
      a: true

inert
^^^^^

  ============   ====================================
  Key            Value
  ============   ====================================
  inert          any
  substitute?    string or boolean
  ============   ====================================

  Mark the given value as "inert", meaning it is treated as insignificant when Unfurl compares configuration to determine if it has changed or when calculating a digest of a configuration.
  This function is transparent except for these internal operations.
  You can use this to avoid false positives -- for example, a configuration script might add a unique timestamp every run so we need to exclude it during comparison.

  The optional ``substitute`` keyword can be used to specify a substitute value to used instead of just ignoring the value. If ``substitute`` key is set to an eval expression it will applied to using the   (exposed as an expression variable named ``value``).

  For example, this strips comments from the value of "my_property" for comparison:

  .. code-block:: YAML

    eval:
      inert:
        eval: my_property
      substitute: "{{ value | regex_replace('(#.*)$', '', multiline=True) }}"


is_function_defined
^^^^^^^^^^^^^^^^^^^

  :function: function name of a expression function

Evaluates to true if the given expression function is available.
In the following example, the first expression returns true normally but false if a safe evaluation context.
The second expression always returns false.

.. code-block:: YAML

    eval:
      is_function_defined: get_env

    eval:
      is_function_defined: nope

lookup
^^^^^^

  ========= ===============================
  Key       Value
  ========= ===============================
  lookup    {name: args,
            kwargs*: value}
  ========= ===============================

  .. code-block:: YAML

      eval:
        lookup:
          env: TEST_ENV

      eval:
        lookup:
          env: [TEST_ENV, default]

      eval:
        lookup:
          url: https://example.com/foo.txt
          validate_certs: true

local
^^^^^

  Return the value of the given `local <locals>` declared in the current environment.

or
^^

  Evaluates each item until an item evaluates as true, returns that value or false.

not
^^^

  Evaluates the item and returns its negation.

python
^^^^^^

  ======== =========================================
  Key      Value
  ======== =========================================
  python   path#function_name | module.function_name
  args?    mapped_value
  ======== =========================================

  .. code-block:: YAML

    eval:
      python: path/to/src.py#func

    # or:

    eval:
      python: python_module.func

    # with args:

    eval:
      python: python_module.func
      args:   foo

  Execute the given python function and evaluate to its return value.
  If the path to the python script is a relative path, it will be treated as relative to the current source file
  (ie. the template file that is invoking the expression).
  The function will being invoke the current `RefContext` as the first argument.
  If ``args`` is declared, its value will passed as a second argument to the function.

scalar
^^^^^^

Parse the given string into a scalar, e.g. "5 mb". The string should match the syntax expected for TOSCA scalar-unit types.
For example:

  .. code-block:: YAML

    eval:
      add:
      - eval:
          scalar: "5 mb"
      - eval:
          scalar: "1GB"


scalar_value
^^^^^^^^^^^^

  Convert a scalar to a number denominated by the given unit.
  If the ``scalar_value`` is a string, parse it as a scalar.
  If the ``scalar_value`` is a number assume it is already in the given unit.
  If the ``unit`` keyword is omitted, use the unit parsed from the scalar.

  Return a float or an int depending on the  "round" key, if a integer the number of digits to round to, or "ceil', "floor" to round up or down to the nearest integer.
  If round is omitted or null, round to the nearest integer unless the absolute value is less than 1.

  ============   ====================================
  Key            Value
  ============   ====================================
  scalar_value   scalar, string, or number
  unit?          unit
  round?         "ceil" | "floor" | "round" | integer
  ============   ====================================

  The example below will evaluate to 0.01:

  .. code-block:: YAML

    eval:
      scalar_value: "6 mb"
      unit: "gb"
      round: 2

secret
^^^^^^

  Return the value of the given :std:ref:`secret <secrets>` declared in the current environment. It will be marked as sensitive.

semver_match
^^^^^^^^^^^^

  True if the version satisfies the `version requirement <Version Requirements>`, as the ``version`` constraint checks it.
  Plain comparisons like `lt` compare versions as strings, so "1.10.0" sorts before "1.9.0".
  If the version is null, the result is false.
  A malformed requirement is an error.
  This example is true if the instance's ``version`` attribute is below 2.0:

  .. code-block:: YAML

    eval:
      semver_match: ["<2.0", {eval: .::version}]

  In the Python DSL, import ``semver_match`` from ``unfurl.tosca_plugins.functions``.

sensitive
^^^^^^^^^

  Mark the given value as sensitive.

tempfile
^^^^^^^^

  Create local, temporary file with the specified content.
  It will be deleted after ``unfurl`` process exits.

  .. code-block:: YAML

    eval:
      tempfile: "contents"
      encoding: vault
      suffix: .json

  ========= ===============================
  Key       Value
  ========= ===============================
  tempfile  contents
  encoding? "binary" | "vault" | "json" | "yaml" | `"env" <https://hexdocs.pm/dotenvy/dotenv-file-format.html>`_ | python_text_encoding
  suffix?
  ========= ===============================

  If ``encoding`` isn't specified, the file extension specified by ``suffix`` is used;
  if neither is specified, the encoding will be determined by the content, either utf8 text, binary or json or a 0 byte file if the content is null.

template
^^^^^^^^

Evaluate file or inline contents as an Ansible-flavored Jinja2 template.

.. code-block:: YAML

  eval:
    template:
      path: path/to/template.j2

.. code-block:: YAML

  eval:
    template: >
      {%if testVar %}success{%else%}failed{%endif%}
  vars:
    testVar: true

to_dns_label
^^^^^^^^^^^^

Convert the given argument (see :std:ref:`to_label` for full description) to a DNS label (a label is the name separated by "." in a domain name).
The maximum length of each label is 63 characters and can include
alphanumeric characters and hyphens but a domain name must not commence or end with a hyphen.

Invalid characters are replaced with "--".

to_env
^^^^^^

Update the environment variables for the current operation.
with the rules described in `Environment Variables`.

==================  ====================================
  Key               Value
==================  ====================================
to_env              map
update_os_environ?  boolean
==================  ====================================

If ``update_os_environ`` is true update the environment variables for the current process,
(and those changes will persist after the operation completes).  For example:

.. code-block:: YAML

  eval:
    to_env:
      FOO: bar  # set FOO = bar
      -BAZ:     # delete BAZ
    update_os_environ: true

to_googlecloud_label
^^^^^^^^^^^^^^^^^^^^

Convert the given argument (see :std:ref:`to_label` for full description) to a string following Google Cloud's `label requirements <https://cloud.google.com/resource-manager/docs/creating-managing-labels#requirements>`_.

Invalid characters are replaced with "__".

to_kubernetes_label
^^^^^^^^^^^^^^^^^^^

Convert the given argument (see :std:ref:`to_label` for full description) to a kubernetes label
following the rules found `here <https://kubernetes.io/docs/concepts/overview/working-with-objects/labels/#syntax-and-character-set>`_.

If the argument is a size scalar-unit, it is converted to a string following the `Kubernetes quantity syntax <https://pkg.go.dev/k8s.io/apimachinery/pkg/api/resource#Quantity>`_.

Invalid characters are replaced with "__".


to_label
^^^^^^^^

Convert a string to a label with the constraints specified as keyword parameters
defined in the table below. If given a dictionary, all keys and string values are converted.
If give a list, ``to_label`` is applied to each item and concatenated using ``sep``.

When given a list each item is truncated proportionally. The example below returns "longpr.name.suffi.RC"
("RC" is a digest of the original value, added when truncating to reduce the likelihood of duplicate name clashes.)

.. code-block:: YAML

  eval:
    to_label:
    - longprefix
    - name
    - suffix
    sep: .
    max: 20


This following example returns "X1_CONVERT". ``digestlen`` is set to 0 to skip appending a digest.

.. code-block:: YAML

  eval:
    to_label: "1 convert me"
    replace: _
    max: 10
    case: upper
    digestlen: 0

============= ==========================================================================================
Key           Value
============= ==========================================================================================
allowed       Allowed characters. Regex character ranges and character classes. Defaults to "\w" (equivalent to ``a-zA-Z0-9_``)
replace       String Invalidate. Defaults to "" (remove the characters).
start         Allowed characters for the first character. Regex character ranges and character classes. Defaults to "a-zA-Z"
start_prepend If the start character is invalid, prepend with this string (Default: "x")
end           Allowed trailing characters. Regex character ranges and character classes. Invalid characters are removed if set.
max           Maximum length of label (Default: 63 (the maximum for a DNS name))
case          Case for label, one of "lower", "upper", "any" (no conversion) (Default: "any")
sep           Separator to use when concatenating a list. (Default: "")
digest        If present, append a short digest of derived from concatenating the label with this digest. If omitted, a digest is only appended when the label is truncated. (Default: null)
digestlen     If a digest is needed, the length of the digest to include in the label. 0 to disable. Default: 3 or 2 if max < 32
============= ==========================================================================================

urljoin
^^^^^^^

Evaluate a list of url components to a relative or absolute URL,
where the list is ``[scheme, host, port, path, query, fragment]``.

The list must have at least two items (``scheme`` and ``host``) present
but if either or both are empty a relative or scheme-relative URL is generated.
If all items are empty, ``null`` is returned.
The ``path``, ``query``, and ``fragment`` items are url-escaped if present.
Default ports (80 and 443 for ``http`` and ``https`` URLs respectively) are omitted even if specified
-- the following examples both evaluate to "http://localhost/path?query#fragment":

.. code-block:: YAML

  eval:
    urljoin: [http, localhost, 80, path, query, fragment]

  eval:
    urljoin: [http, localhost, "", path, query, fragment]


validate_json
^^^^^^^^^^^^^

  Return true if the first argument conforms to the JSON schema supplied as the second argument.

Special keys
~~~~~~~~~~~~~
Built-in keys start with a leading **.**. On an instance or a template, a
query path reads only the keys listed here, in every mode. A key that names
one of Unfurl's internal attributes reads nothing, and Unfurl logs a warning
naming the key. A key that matches nothing, such as a misspelling, is an
error. Each key applies to the kinds of object that have it: an artifact's
keys only on an artifact, for example. On a map, such as ``.attributes``, a
key that starts with **.** is an ordinary key.

======================== =======================================================================
**.**                    self
**..**                   parent
.active                  whether the instance is active
.all                     Dictionary of all the resources in the current topology,
.ancestors               self and parents
.apex                    Root ancestor of the outermost topology
.artifact_dependencies   an artifact's dependencies
.artifacts               map with artifact names as keys and artifact instances as values
.attributes              the instance's attributes
.capabilities            list of capabilities
.capability              the capability a relationship targets
.configured_by           Follow .sources, filtering by the ``Configures`` relationship
.created                 the change that created the instance, or the instance that manages it
.customized              whether the instance is customized, so Unfurl won't reconfigure it
.default_relationships   the topology's default relationships
.deploy_path             an artifact's deploy path
.deployment              Name of the ensemble
.descendants             (including self)
.file                    an artifact's file
.hosted_on               Follow only ``HostedOn`` relationships and ``host`` requirements, recursively
.instances               child instances (via the ``HostedOn`` relationship)
.intent                  an artifact's intent
.key                     the instance's key
.last_change             when the instance last changed
.last_config_change      when the instance's configuration last changed
.last_state_change       when the instance's state last changed
.local_status            the instance's own status, without its dependencies'
.manual_override_status  a status set by hand that overrides the computed one
.missing                 whether the instance is missing
.name                    name of this instance
.names                   map of the names a key can look up on this instance
.nested_key              the instance's key, relative to the outermost topology
.nested_name             the instance's name, relative to the outermost topology
.operational             whether the instance is operational
.order                   an artifact's order
.owner                   parent or source if embedded instance otherwise self
.parent                  parent, as **..**
.parents                 list of parents starting from root
.path                    an artifact's path
.permissions             an artifact's permissions
.present                 whether the instance is present
.priority                the instance's priority
.protected               whether the instance is protected from deletion
.readonly                whether the instance is read-only
.relationships           list of relationships that target this capability
.repository              repository associated with this artifact or resource
.required                whether the instance is required
.requirements            list of requirements
.root                    root ancestor of the current topology.
.shadow                  the instance it shadows, from an external manifest or a nested topology
.source                  SOURCE node if instance is a relationship
.sources                 map with requirement names as keys and source instances as values
.state                   the instance's :class:`unfurl.support.NodeState`
.status                  the instance's :class:`unfurl.support.Status`
.super                   map of properties defined on the template's type or base type
.target                  TARGET node if instance is a relationship, or an artifact's target
.targets                 map with requirement names as keys and target instances as values
.template                the instance's template
.tosca_id                unique id of this instance
.tosca_name              name of the instance's TOSCA template
.type                    name of instance's TOSCA type
.uri                     Unique URI for this instance (`URI<uris>` plus the tosca_id)
======================== =======================================================================

Expressions that Unfurl evaluates on templates rather than instances, such
as decorators, node filters and conditional imports, read these keys from
the table above: **.**, **..**, ``.all``, ``.ancestors``, ``.artifacts``,
``.capabilities``, ``.capability``, ``.configured_by``, ``.file``,
``.hosted_on``, ``.key``, ``.name``, ``.nested_name``, ``.owner``,
``.parent``, ``.parents``, ``.readonly``, ``.relationships``, ``.required``,
``.requirements``, ``.root``, ``.source``, ``.sources``, ``.target``,
``.targets``, ``.type`` and ``.uri``. They also read these:

=================== ====================================================================
.abstract           the template's ``substitute`` or ``select`` directive, if it has one
.default_for        what a relationship template is the default for
.dependencies       an artifact template's dependencies
.directives         the template's directives
.member_groups      a group's member groups
.metadata           the template's metadata
.primary_provider   the topology's ``primary_provider`` connection
.requirements_dict  the template's requirements, by name
.substitute_of      the template a topology substitutes
.substitution       the topology that substitutes a template
.substitution_node  the topology's substitution node
=================== ====================================================================
